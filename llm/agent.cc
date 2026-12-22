/*
 *  agent.cc - LLM agent bridge for Exult.
 *
 *  Copyright (C) 2026  The Exult Team
 *
 *  This program is free software; you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation; either version 2 of the License, or
 *  (at your option) any later version.
 *
 *  This program is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *  GNU General Public License for more details.
 *
 *  You should have received a copy of the GNU General Public License
 *  along with this program; if not, write to the Free Software
 *  Foundation, Inc., 59 Temple Place - Suite 330, Boston, MA 02111-1307, USA.
 */

#ifdef HAVE_CONFIG_H
#	include <config.h>
#endif

#ifdef USE_LLM_AGENT

#include "Astar.h"
#include "barge.h"
#include "chunks.h"
#include "chunkter.h"
#include "actions.h"
#include "paths.h"
#include "agent.h"
#include "agentserver.h"

#include "actors.h"
#include "schedule.h"
#include "gameclk.h"
#include "exult.h"
#include "game.h"
#include "gamewin.h"
#include "ucmachine.h"
#include "conversation.h"
#include "tiles.h"
#include "objs.h"
#include "find_nearby.h"
#include "gamemap.h"
#include "keyactions.h"
#include "exult_constants.h"
#include "party.h"
#include "Gump_manager.h"
#include "spellbook.h"
#include "Sign_gump.h"
#include "Notebook_gump.h"
#include "Slider_gump.h"
#include "contain.h"
#include "objiter.h"
#include "ready.h"
#include "effects.h"
#include "egg.h"
#include "utils.h"
#include "Audio.h"
#include "items.h"
#include "shapeid.h"
#include "U7obj.h"
#include "fnames.h"
#include "ibuf8.h"
#include "palette.h"
#include "vgafile.h"
#include "combat.h"
#include "ammoinf.h"
#include "weaponinf.h"

#include <SDL3/SDL.h>

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <map>
#include <queue>
#include <sstream>
#include <set>
#include <string>
#include <vector>

using std::string;

// A person's name as people say it: the game data has "Lord_British", and the
// agent kept one set of notes on him and another on "Lord British".
static string person_name(const Game_object* who) {
	string name = who->get_name();
	std::replace(name.begin(), name.end(), '_', ' ');
	return name;
}

// 1 if there is nothing in it: of two bodies lying on one spot, "the body" is
// the one worth searching (a fresh deer lay on top of an emptied one).
static int holds_nothing(Game_object* obj) {
	Container_game_object* const c = obj->as_container();
	return !c || c->get_objects().is_empty();
}

// Would walking here poison him? (Swamp, unless he is dressed for it.)
static bool poisons_at(Actor* who, const Tile_coord& t) {
	if (t.tz != 0) {
		return false;
	}
	Game_window* gwin = Game_window::get_instance();
	bool         water;
	bool         poison;
	Actor::get_tile_info(
			who, gwin, gwin->get_map()->get_chunk(t.tx / c_tiles_per_chunk, t.ty / c_tiles_per_chunk),
			t.tx % c_tiles_per_chunk, t.ty % c_tiles_per_chunk, water, poison);
	return poison;
}

// Caltrops, fire or the like on this tile, or null.
static Egg_object* harm_at(const Tile_coord& t) {
	Map_chunk* const ch = Game_window::get_instance()->get_map()->get_chunk(t.tx / c_tiles_per_chunk, t.ty / c_tiles_per_chunk);
	return ch->find_field(t.tx, t.ty);
}

// Start the Avatar walking a path AND have the party come along. A mouse-driven
// walk sets this on the action (Game_window::start_actor); walk_path_to_tile
// alone does not, so the companions stood where they were while the agent
// crossed the town and left by the gate without them.
static bool agent_walk_to(
		Actor* av, const Tile_coord& dest, int speed = 250, int delay = 0, int dist = 0,
		int maxblk = 3) {
	if (!av) {
		return false;
	}
	// As Game_window::start_actor: whoever was sitting (a ship's bench, a
	// chair) gets up for good. Otherwise they all went back to their seats
	// when the walk was over, across half an island.
	const int sched = av->get_schedule_type();
	if (sched != Schedule::follow_avatar && sched != Schedule::combat && !av->get_flag(Obj_flags::asleep)) {
		Game_window* const gwin = Game_window::get_instance();
		av->set_schedule_type(Schedule::follow_avatar);
		Party_manager* const party = gwin->get_party_man();
		for (int i = 0; i < party->get_count(); ++i) {
			Actor* const npc = gwin->get_npc(party->get_member(i));
			if (npc && !npc->get_flag(Obj_flags::asleep) && !npc->is_dead()) {
				npc->set_schedule_type(Schedule::follow_avatar);
			}
		}
	}
	if (!av->walk_path_to_tile(dest, speed, delay, dist, maxblk)) {
		// People standing in the only way (companions on a narrow spit, in a
		// corridor) are not walls: they step aside when the Avatar walks into
		// them. Plan again, through them.
		av->set_action(new Path_walking_actor_action(new Astar(), maxblk));
		av->set_action(av->get_action()->walk_to_tile(av, av->get_tile(), dest, dist, true));
		if (!av->get_action()) {
			return false;
		}
		av->start(speed, delay);
	}
	if (Actor_action* act = av->get_action()) {
		act->set_get_party(true);
	}
	return true;
}

namespace LLM_agent {
	bool door_is_closed(Game_object* obj);    // defined below
	bool npc_out_of_sight(Actor* npc);          // defined below
	bool Agent_server_running();                // agentserver.cc
}

namespace {

	// ------------------------------------------------------------------
	//  Minimal JSON output helpers.
	// ------------------------------------------------------------------

	string json_escape(const string& s) {
		string out;
		out.reserve(s.size() + 8);
		for (const char c : s) {
			switch (c) {
			case '"':
				out += "\\\"";
				break;
			case '\\':
				out += "\\\\";
				break;
			case '\n':
				out += "\\n";
				break;
			case '\r':
				out += "\\r";
				break;
			case '\t':
				out += "\\t";
				break;
			default:
				if (static_cast<unsigned char>(c) < 0x20) {
					char buf[8];
					std::snprintf(buf, sizeof(buf), "\\u%04x", c);
					out += buf;
				} else {
					out += c;
				}
				break;
			}
		}
		return out;
	}

	string json_str(const string& key, const string& val) {
		return "\"" + key + "\":\"" + json_escape(val) + "\"";
	}

	string json_int(const string& key, long val) {
		return "\"" + key + "\":" + std::to_string(val);
	}

	string json_bool(const string& key, bool val) {
		return "\"" + key + "\":" + (val ? "true" : "false");
	}

	// ------------------------------------------------------------------
	//  Minimal JSON input helpers.  These are intentionally tiny: the
	//  request protocol is machine-generated and shallow, so we only need
	//  to pull scalar values out of a flat-ish object by key.  This is not
	//  a general JSON parser and does not validate the whole document.
	// ------------------------------------------------------------------

	// Find the raw value text following "key": in json, starting at pos.
	// Returns true and sets [vstart,vend) to the value span if found.
	bool find_value(const string& json, const string& key, size_t& vstart, size_t& vend) {
		const string needle = "\"" + key + "\"";
		size_t       k      = json.find(needle);
		while (k != string::npos) {
			size_t c = json.find(':', k + needle.size());
			if (c == string::npos) {
				return false;
			}
			size_t p = c + 1;
			while (p < json.size() && std::isspace(static_cast<unsigned char>(json[p]))) {
				++p;
			}
			if (p >= json.size()) {
				return false;
			}
			vstart = p;
			if (json[p] == '"') {    // string value
				size_t q = p + 1;
				while (q < json.size() && json[q] != '"') {
					if (json[q] == '\\') {
						++q;
					}
					++q;
				}
				vend = std::min(q + 1, json.size());
			} else if (json[p] == '{') {    // object value: match braces
				int    depth = 0;
				size_t q     = p;
				bool   instr = false;
				for (; q < json.size(); ++q) {
					const char ch = json[q];
					if (instr) {
						if (ch == '\\') {
							++q;
						} else if (ch == '"') {
							instr = false;
						}
					} else if (ch == '"') {
						instr = true;
					} else if (ch == '{') {
						++depth;
					} else if (ch == '}') {
						if (--depth == 0) {
							++q;
							break;
						}
					}
				}
				vend = std::min(q, json.size());
			} else {    // number/bool/null: up to , } ] or whitespace
				size_t q = p;
				while (q < json.size() && json[q] != ',' && json[q] != '}' && json[q] != ']'
					   && !std::isspace(static_cast<unsigned char>(json[q]))) {
					++q;
				}
				vend = q;
			}
			return true;
		}
		return false;
	}

	// Get a string field's decoded value (quotes stripped, basic escapes).
	bool get_string(const string& json, const string& key, string& out) {
		size_t s;
		size_t e;
		if (!find_value(json, key, s, e) || s >= json.size() || json[s] != '"') {
			return false;
		}
		out.clear();
		for (size_t i = s + 1; i + 1 <= e - 1 && i < json.size(); ++i) {
			char c = json[i];
			if (c == '"') {
				break;
			}
			if (c == '\\' && i + 1 < json.size()) {
				char n = json[++i];
				switch (n) {
				case 'n':
					out += '\n';
					break;
				case 't':
					out += '\t';
					break;
				case 'r':
					out += '\r';
					break;
				default:
					out += n;
					break;
				}
			} else {
				out += c;
			}
		}
		return true;
	}

	bool get_int(const string& json, const string& key, long& out) {
		size_t s;
		size_t e;
		if (!find_value(json, key, s, e)) {
			return false;
		}
		string tok = json.substr(s, e - s);
		if (!tok.empty() && tok.front() == '"') {
			tok = tok.substr(1, tok.size() >= 2 ? tok.size() - 2 : 0);
		}
		try {
			out = std::stol(tok);
		} catch (...) {
			return false;
		}
		return true;
	}

	// Extract the raw JSON text of a nested object field (for "action").
	bool get_object(const string& json, const string& key, string& out) {
		size_t s;
		size_t e;
		if (!find_value(json, key, s, e) || s >= json.size() || json[s] != '{') {
			return false;
		}
		out = json.substr(s, e - s);
		return true;
	}

	// ------------------------------------------------------------------
	//  ASCII map grid.
	// ------------------------------------------------------------------

	// Build a top-down character grid of the tiles around the avatar so the
	// LLM can reason about geometry and navigate around obstacles without any
	// image/OCR.  North is up (decreasing ty), east is right (increasing tx).
	//
	// Legend:
	//   @  the avatar (always at center)
	//   &  a living NPC
	//   x  a dead NPC / body
	//   *  a takeable/interactable object
	//   #  a blocked/impassable tile (wall, gate, water, furniture)
	//   .  open, walkable ground
	//   v  a drop-off (only when elevated): open ground lies BELOW this tile -
	//      you're on an edge/wall-top, not blocked by a wall. goto it to descend.
	std::string build_grid(Actor* av, int rx, int ry) {
		Game_window* gwin = Game_window::get_instance();
		Game_map*    gmap = gwin ? gwin->get_map() : nullptr;
		if (!av || !gmap) {
			return std::string();
		}
		const Tile_coord at   = av->get_tile();
		const int        dimx = 2 * rx + 1;
		const int        dimy = 2 * ry + 1;

		// Start from terrain/blocking, then overlay objects and NPCs.
		std::vector<std::string> rows(dimy, std::string(dimx, '#'));

		// Walkability via 3D REACHABILITY BFS from the avatar. The world is 3D:
		// stairs raise you to a wall-top / upper floor and only climb from the
		// correct approach tile. A single-Z occupancy test (or a one-step check)
		// mis-marks wall-tops as solid and can't tell that a stairs tile is
		// reachable only from its bottom step. So we FLOOD-FILL using the
		// avatar's own step primitive (Actor::is_blocked), which returns the
		// resulting standing height (new_lift) for each step - naturally
		// climbing stairs, walking elevated walkways, and refusing side
		// approaches. A tile is '.' (walkable) iff the BFS can stand on it.
		const int move_flags = av->get_type_flags();
		const int av_h       = std::max<int>(1, av->get_info().get_3d_height());
		// A 2D map shows ONE z-slice: the band the avatar's body occupies. An
		// object is part of that slice iff its vertical span overlaps it - so
		// the wall you stand ON (top == your feet) and the ground below are
		// not drawn, while anything rising into your space is.
		auto on_our_level = [&](const Game_object* o) {
			const int oz = o->get_tile().tz;
			return oz < at.tz + av_h && oz + o->get_info().get_3d_height() > at.tz;
		};
		{
			// Per-cell best-known standing tz reached by the BFS (-128 = unseen).
			std::vector<int> reach(dimx * dimy, -128);
			auto idx = [&](int gx, int gy) { return gy * dimx + gx; };
			std::deque<std::pair<int, int>> bfs;  // grid (gx,gy)
			const int cxg = rx, cyg = ry;         // avatar at grid center
			reach[idx(cxg, cyg)] = at.tz;
			bfs.emplace_back(cxg, cyg);
			rows[cyg][cxg] = '.';
			static const int ndx[8] = {0, 0, 1, -1, 1, 1, -1, -1};
			static const int ndy[8] = {-1, 1, 0, 0, -1, 1, -1, 1};
			while (!bfs.empty()) {
				auto [gx, gy] = bfs.front();
				bfs.pop_front();
				const int fz = reach[idx(gx, gy)];
				const Tile_coord from(
						(at.tx + (gx - cxg) + c_num_tiles) % c_num_tiles,
						(at.ty + (gy - cyg) + c_num_tiles) % c_num_tiles, fz);
				for (int d = 0; d < 8; ++d) {
					const int nx = gx + ndx[d];
					const int ny = gy + ndy[d];
					if (nx < 0 || nx >= dimx || ny < 0 || ny >= dimy) {
						continue;
					}
					if (reach[idx(nx, ny)] != -128) {
						continue;    // already reached
					}
					Tile_coord to(
							(at.tx + (nx - cxg) + c_num_tiles) % c_num_tiles,
							(at.ty + (ny - cyg) + c_num_tiles) % c_num_tiles, fz);
					Tile_coord fromc = from;
					bool blocked = av->is_blocked(to, &fromc, move_flags);
					if (blocked) {
						// A companion in the way steps aside.
						Game_object* const in_way = Game_object::find_blocking(to);
						Actor* const       who    = in_way ? in_way->as_actor() : nullptr;
						blocked = !who || who->get_party_id() < 0;
					}
					if (!blocked) {
						reach[idx(nx, ny)] = to.tz;   // resulting standing height
						rows[ny][nx] = '.';
						bfs.emplace_back(nx, ny);
					}
				}
			}

			// EDGE / DROP-OFF pass: any tile still '#' after the BFS is either
			// solid structure at our level OR empty AIR with walkable ground
			// BELOW (e.g. the grass outside a thin town wall, seen from up on
			// the battlement). Rendering both as '#' lies: it paints open space
			// as if it were a wall. Only meaningful when we're ELEVATED (at.tz
			// > 0); at ground level a '#' really is blocked. So when elevated,
			// probe each '#' cell downward for a standable surface and mark it
			// 'v' (a drop-off: not walkable from here, but open ground is below
			// - you'd descend, not bump a wall).
			if (at.tz > 0) {
				for (int gy = 0; gy < dimy; ++gy) {
					for (int gx = 0; gx < dimx; ++gx) {
						if (rows[gy][gx] != '#') {
							continue;
						}
						const Tile_coord probe(
								(at.tx + (gx - cxg) + c_num_tiles) % c_num_tiles,
								(at.ty + (gy - cyg) + c_num_tiles) % c_num_tiles,
								at.tz);
						Game_map* gm = gwin->get_map();
						Map_chunk* pc = gm ? gm->get_chunk(
								probe.tx / c_tiles_per_chunk,
								probe.ty / c_tiles_per_chunk) : nullptr;
						if (!pc) {
							continue;
						}
						pc->setup_cache();
						const int plx = probe.tx % c_tiles_per_chunk;
						const int ply = probe.ty % c_tiles_per_chunk;
						// One test at OUR height, allowed to fall all the way to
						// the ground: blocked only if something occupies our
						// level there. (A max_drop of 0 made the engine report
						// "no floor" as blocked, so the air beside a narrow wall
						// rendered as solid.) Landing lower = open air over
						// ground; landing at our height = a floor at this level
						// the BFS just couldn't reach.
						int nl = at.tz;
						if (!pc->is_blocked(av_h, at.tz, plx, ply, nl, move_flags,
											at.tz, 0)) {
							rows[gy][gx] = nl < at.tz ? 'v' : '.';
						}
					}
				}
			}

			// Swamp: walkable, but it poisons. A player sees it on the screen.
			if (at.tz == 0) {
				for (int gy = 0; gy < dimy; ++gy) {
					for (int gx = 0; gx < dimx; ++gx) {
						if (rows[gy][gx] != '.') {
							continue;
						}
						const int wx = (at.tx + (gx - cxg) + c_num_tiles) % c_num_tiles;
						const int wy = (at.ty + (gy - cyg) + c_num_tiles) % c_num_tiles;
						if (poisons_at(av, Tile_coord(wx, wy, 0))) {
							rows[gy][gx] = '%';
						}
					}
				}
			}
		}

		// Caltrops, fire: one can walk there, and is hurt.
		for (int gy = 0; gy < dimy; ++gy) {
			for (int gx = 0; gx < dimx; ++gx) {
				if (rows[gy][gx] == '.'
					&& harm_at(Tile_coord(
							(at.tx + (gx - rx) + c_num_tiles) % c_num_tiles, (at.ty + (gy - ry) + c_num_tiles) % c_num_tiles,
							at.tz))) {
					rows[gy][gx] = '!';
				}
			}
		}

		auto plot = [&](int tx, int ty, char c) {
			int dx = tx - at.tx;
			int dy = ty - at.ty;
			// Handle world wrap for the shortest delta.
			if (dx > c_num_tiles / 2) {
				dx -= c_num_tiles;
			} else if (dx < -c_num_tiles / 2) {
				dx += c_num_tiles;
			}
			if (dy > c_num_tiles / 2) {
				dy -= c_num_tiles;
			} else if (dy < -c_num_tiles / 2) {
				dy += c_num_tiles;
			}
			if (dx < -rx || dx > rx || dy < -ry || dy > ry) {
				return;
			}
			rows[dy + ry][dx + rx] = c;
		};

		// Object layer.
		{
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, (rx > ry ? rx : ry), 128);
			for (Game_object* obj : objs) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				const Shape_info& info = obj->get_info();
				const Tile_coord  ot   = obj->get_tile();
				// Z-LEVEL RULE (2D map = the avatar's current z-slice):
				//   * STRUCTURE (building-class walls/roofs/floors/windows, and
				//     the blocking glyphs below: scenery, fences, water) is
				//     drawn ONLY if it occupies the avatar's height band
				//     (on_our_level). Standing on a wall, the ground-level
				//     buildings, trees and the wall itself are not drawn.
				//   * NON-STRUCTURE OBJECTS (items, containers, bodies, signs)
				//     are shown regardless of z if nearby - so you can still
				//     see a chest on the floor above or a body below.
				//     Stairs/ladders (transitions) always show.
				const bool at_level = on_our_level(obj);
				if (info.get_shape_class() == Shape_info::building && !at_level) {
					continue;    // structure not at our level
				}
				if (info.is_door()) {
					// '+' = closed door (can be opened), '/' = open door.
					const bool closed = LLM_agent::door_is_closed(obj);
					plot(ot.tx, ot.ty, closed ? '+' : '/');
					continue;
				}
				if (obj->get_name().empty()) {
					continue;
				}
				// Glyphs earn their place ONLY if they add navigational value
				// the "objects" list can't: walkability, routes, and loot/exit
				// locations. Item IDENTITY lives in the objects list, so we do
				// NOT spend glyphs distinguishing tree/wall/furniture/sign - they
				// are all just BLOCKED tiles for movement and already show as '#'
				// from the blocking layer. We only override '#' when the glyph
				// tells the agent something actionable about that tile.
				const std::string nm  = obj->get_name();
				std::string        low = nm;
				std::transform(low.begin(), low.end(), low.begin(), ::tolower);
				const bool is_exit =
						(low.find("portcullis") != std::string::npos
						 || low.find("gateway") != std::string::npos
						 || low.find("stair") != std::string::npos
						 || low.find("ladder") != std::string::npos
						 || low.find("trapdoor") != std::string::npos
						 || (low.find("gate") != std::string::npos
							 && low.find("fence") == std::string::npos));
				char g = 0;    // 0 => leave the underlying terrain/'#' as-is
				if (is_exit) {
					g = 'E';    // an EXIT/route: town gate, stairs, ladder
				} else if (info.is_body_shape()) {
					// Lootable (container) body vs a corpse with nothing to take.
					g = obj->as_container() ? 'b' : 'x';
				} else if (info.is_water()) {
					g = '~';    // water (blocks walking)
				} else if (info.get_shape_class() == Shape_info::container) {
					g = 'n';    // container you can search for loot
				} else if (low.find("fence") != std::string::npos
						   || low.find("rail") != std::string::npos) {
					g = '=';    // linear barrier (look for a gap/gate)
				} else if (info.get_shape_class() == Shape_info::building) {
					// A BUILDING structure (roof/wall/window). Give it its own
					// glyph so the agent can SEE building footprints/outlines and
					// map the town by its buildings - like a human does in-game -
					// instead of every obstacle collapsing into one '#'.
					g = 'W';
				} else if (low.find("tree") != std::string::npos
						   || info.is_solid()) {
					// Natural/scenery obstacle (tree, boulder, furniture): reads
					// as a plain wall for walkability; identity is in objects[].
					g = '#';
				} else {
					g = '*';    // a loose named item on the ground (pickup-able)
				}
				// Blocking glyphs are structure too: only at our level.
				if ((g == '#' || g == '=' || g == '~') && !at_level) {
					g = 0;
				}
				if (g) {
					plot(ot.tx, ot.ty, g);
				}
			}
		}

		// NPC layer (on top).
		{
			std::vector<Actor*> npcs;
			gwin->get_nearby_npcs(npcs);
			for (Actor* npc : npcs) {
				if (!npc || npc == av) {
					continue;
				}
				const Tile_coord nt = npc->get_tile();
				char glyph;
				if (npc->is_dead()) {
					// Lootable corpse (container) vs one with nothing to take.
					glyph = npc->as_container() ? 'b' : 'x';
				} else if (npc->get_party_id() >= 0) {
					glyph = 'C';                       // party companion
				} else {
					glyph = '&';                       // other NPC
				}
				plot(nt.tx, nt.ty, glyph);
			}
		}

		// Avatar at center.
		rows[ry][rx] = '@';

		// Join rows with \n.
		std::string out;
		out.reserve(dimy * (dimx + 1));
		for (int i = 0; i < dimy; ++i) {
			if (i) {
				out += '\n';
			}
			out += rows[i];
		}
		return out;
	}

	// ------------------------------------------------------------------
	//  Maps for the agent: what stands where, and what can be walked to.
	// ------------------------------------------------------------------

	// What a thing in the way is, as a letter of the map; 0 for nothing much.
	char obstacle_kind(const std::string& low, const Shape_info& info) {
		const auto has = [&low](const char* w) {
			return low.find(w) != std::string::npos;
		};
		if (has("mountain") || has("cavern") || has("outcropping") || has("boulder") || has("large rock")
			|| low == "rock") {
			return '^';
		}
		if (has("tree") || has("bush") || has("cactus")) {
			return 'T';
		}
		if (info.is_water()) {
			return '~';
		}
		if (has("fence") || has("rail")) {
			return '=';
		}
		if (info.get_shape_class() == Shape_info::building || has("wall") || has("window")
			|| has("fortress") || has("castle")) {
			return 'W';
		}
		return info.is_solid() ? 'o' : 0;
	}

	std::string lower_name(const Game_object* obj) {
		std::string low = obj->get_name();
		std::transform(low.begin(), low.end(), low.begin(), ::tolower);
		return low;
	}

	bool leads_up_or_down(const std::string& low) {
		return low.find("stair") != std::string::npos || low.find("ladder") != std::string::npos
			   || low.find("trapdoor") != std::string::npos;
	}

	// A floor is 5 high; what stands on a table is on the same floor.
	int floor_of(int tz) {
		return tz >= 0 ? tz / 5 : -((-tz + 4) / 5);
	}

	// A step, whoever may be standing there: people move.
	bool can_step(Actor* av, const Tile_coord& from, Tile_coord& to, int move_flags) {
		Tile_coord       f = from;
		const Tile_coord t = to;
		if (!av->is_blocked(to, &f, move_flags)) {
			return true;
		}
		Game_object* const in_way = Game_object::find_blocking(t);
		if (!in_way || !in_way->as_actor()) {
			return false;
		}
		to = t;
		return true;
	}

	const int step_x[8] = {0, 1, 0, -1, 1, 1, -1, -1};
	const int step_y[8] = {-1, 0, 1, 0, -1, 1, 1, -1};

	// The tiles in view: for each what is there, and whether one can walk to it
	// without leaving the view; the stairs, and where the view can be left.
	std::string survey_view(Actor* av, int rx, int ry) {
		Game_window* const gwin  = Game_window::get_instance();
		const Tile_coord   at    = av->get_tile();
		const int          w     = 2 * rx + 1;
		const int          h     = 2 * ry + 1;
		const int          flags = av->get_type_flags();
		const int          tall  = std::max<int>(1, av->get_info().get_3d_height());
		const int          here  = floor_of(at.tz);
		const auto         tile  = [&](int gx, int gy, int tz) {
            return Tile_coord(
                    (at.tx + gx - rx + c_num_tiles) % c_num_tiles, (at.ty + gy - ry + c_num_tiles) % c_num_tiles, tz);
		};
		const auto cell = [&](int tx, int ty, int& gx, int& gy) {
			gx = Tile_coord::delta(at.tx, tx) + rx;
			gy = Tile_coord::delta(at.ty, ty) + ry;
			return gx >= 0 && gx < w && gy >= 0 && gy < h;
		};
		// Everywhere one can walk to, on any floor.
		std::vector<std::set<int>>           stood(w * h);
		std::deque<std::pair<int, int>>      queue;    // Cell, height.
		stood[ry * w + rx].insert(at.tz);
		queue.emplace_back(ry * w + rx, at.tz);
		while (!queue.empty()) {
			const auto [c, tz] = queue.front();
			queue.pop_front();
			for (int d = 0; d < 8; ++d) {
				const int gx = c % w + step_x[d];
				const int gy = c / w + step_y[d];
				if (gx < 0 || gx >= w || gy < 0 || gy >= h) {
					continue;
				}
				Tile_coord to = tile(gx, gy, tz);
				if (can_step(av, tile(c % w, c / w, tz), to, flags) && stood[gy * w + gx].insert(to.tz).second) {
					queue.emplace_back(gy * w + gx, to.tz);
				}
			}
		}
		// What stands at our height.
		std::vector<std::string> rows(h, std::string(w, ' '));
		Game_object_vector       objs;
		Game_object::find_nearby(objs, at, -1, std::max(rx, ry) + 8, 128);
		std::map<std::string, int>              solid;    // What the 'o' are, in tiles.
		std::ostringstream                      stairs;
		std::set<std::pair<int, int>>           told;
		for (Game_object* obj : objs) {
			if (!obj || obj->as_actor()) {
				continue;
			}
			const Shape_info& info = obj->get_info();
			const Tile_coord  ot   = obj->get_tile();
			const std::string low  = lower_name(obj);
			const int         fr   = obj->get_framenum();
			const int         xt   = std::max<int>(1, info.get_3d_xtiles(fr));
			const int         yt   = std::max<int>(1, info.get_3d_ytiles(fr));
			const int         zt   = info.get_3d_height();
			int               gx;
			int               gy;
			if (leads_up_or_down(low)) {
				if (cell(ot.tx, ot.ty, gx, gy) && told.size() < 12) {
					// The steps of one flight are told once.
					bool again = false;
					for (const auto& [sx, sy] : told) {
						again = again || (std::abs(sx - gx) <= 6 && std::abs(sy - gy) <= 6);
					}
					if (!again) {
						told.emplace(gx, gy);
						// The heights one gets to by walking on and about them.
						std::set<int> floors;
						for (int y = std::max(0, gy - yt - 6); y <= std::min(h - 1, gy + 6); ++y) {
							for (int x = std::max(0, gx - xt - 6); x <= std::min(w - 1, gx + 6); ++x) {
								for (const int z : stood[y * w + x]) {
									if (z % 5 == 0) {
										floors.insert(z);
									}
								}
							}
						}
						stairs << (told.size() > 1 ? ",{" : "{") << json_str("name", obj->get_name()) << ','
							   << json_int("tx", ot.tx) << ',' << json_int("ty", ot.ty) << ',' << json_int("tz", ot.tz)
							   << ',' << json_int("top", ot.tz + zt) << ",\"walk_to\":[";
						bool first = true;
						for (const int z : floors) {
							stairs << (first ? "" : ",") << z;
							first = false;
						}
						stairs << "]}";
					}
				}
				continue;
			}
			if (info.is_door() || ot.tz >= at.tz + tall || ot.tz + zt <= at.tz) {
				continue;
			}
			const char kind = obstacle_kind(low, info);
			if (!kind) {
				continue;
			}
			for (int y = 0; y < yt; ++y) {
				for (int x = 0; x < xt; ++x) {
					if (cell(ot.tx - x, ot.ty - y, gx, gy)) {
						if (kind == 'o') {
							++solid[low.empty() ? "shape " + std::to_string(obj->get_shapenum()) : low];
						}
						char& r = rows[gy][gx];
						// What cannot be seen past goes before what stands against it.
						if (r == ' ' || r == 'o' || (r == 'T' && kind != 'o')) {
							r = kind;
						}
					}
				}
			}
		}
		// And the ground.
		for (int gy = 0; gy < h; ++gy) {
			for (int gx = 0; gx < w; ++gx) {
				char&            r    = rows[gy][gx];
				const Tile_coord t    = tile(gx, gy, at.tz);
				int              away = 99;
				for (const int z : stood[gy * w + gx]) {
					if (std::abs(floor_of(z) - here) < std::abs(away)) {
						away = floor_of(z) - here;
					}
				}
				if (away == 0) {
					r = harm_at(t) ? '!' : at.tz == 0 && poisons_at(av, Tile_coord(t.tx, t.ty, 0)) ? '%' : '.';
					continue;
				}
				if (away != 99) {
					r = away > 0 ? '>' : '<';
					continue;
				}
				Map_chunk* const ch = gwin->get_map()->get_chunk(t.tx / c_tiles_per_chunk, t.ty / c_tiles_per_chunk);
				ch->setup_cache();
				const int lx = t.tx % c_tiles_per_chunk;
				const int ly = t.ty % c_tiles_per_chunk;
				int       nl = at.tz;
				if (!ch->is_blocked(tall, at.tz, lx, ly, nl, flags, std::max<int>(1, at.tz), 1)) {
					r = floor_of(nl) < here ? 'v' : ':';
				} else if (r == ' ') {
					r = ch->get_flat(lx, ly).get_info().is_water() ? '~' : '#';
				}
			}
		}
		// Where the view can be left on foot, and what else bounds the way.
		std::ostringstream ways;
		std::ostringstream shut;
		static const char* const side[4] = {"north", "east", "south", "west"};
		bool                     any     = false;
		for (int s = 0; s < 4; ++s) {
			const int len  = s % 2 ? h : w;
			const auto edge = [&](int i) {
				return s == 0 ? i : s == 2 ? (h - 1) * w + i : s == 1 ? i * w + w - 1 : i * w;
			};
			bool open = false;
			for (int i = 0; i < len;) {
				const char r = rows[edge(i) / w][edge(i) % w];
				if (r != '.' && r != '%' && r != '!') {
					++i;
					continue;
				}
				int j = i;
				while (j + 1 < len && std::strchr(".%", rows[edge(j + 1) / w][edge(j + 1) % w])) {
					++j;
				}
				const Tile_coord a = tile(edge(i) % w, edge(i) / w, at.tz);
				const Tile_coord b = tile(edge(j) % w, edge(j) / w, at.tz);
				ways << (any ? ",{" : "{") << json_str("side", side[s]) << ",\"from\":[" << a.tx << ',' << a.ty
					 << "],\"to\":[" << b.tx << ',' << b.ty << "]}";
				any = open = true;
				i          = j + 1;
			}
			if (!open) {
				// What the reachable ground runs up against on that side.
				std::map<char, int> against;
				for (int c = 0; c < w * h; ++c) {
					const int dx = c % w - rx;
					const int dy = c / w - ry;
					const int q  = std::abs(dx) * ry > std::abs(dy) * rx ? (dx > 0 ? 1 : 3) : (dy > 0 ? 2 : 0);
					if (q != s || !std::strchr(".%", rows[c / w][c % w])) {
						continue;
					}
					const int nx = c % w + step_x[s];
					const int ny = c / w + step_y[s];
					if (nx >= 0 && nx < w && ny >= 0 && ny < h && !std::strchr(".%", rows[ny][nx])) {
						++against[rows[ny][nx]];
					}
				}
				std::string kinds;
				for (int n = 0; n < 3 && !against.empty(); ++n) {
					const auto best = std::max_element(against.begin(), against.end(), [](const auto& p, const auto& q) {
						return p.second < q.second;
					});
					kinds += best->first;
					against.erase(best);
				}
				shut << (shut.str().empty() ? "" : ",") << '"' << side[s] << "\":\"" << json_escape(kinds) << '"';
			}
		}
		// Over it all, the things worth knowing that are on our floor; those on
		// another are listed.
		std::ostringstream others;
		int                n_others = 0;
		const auto         put      = [&](const Game_object* obj, const std::string& name, char c) {
            const Tile_coord ot = obj->get_tile();
            int              gx;
            int              gy;
            if (!cell(ot.tx, ot.ty, gx, gy)) {
                return;
            }
            if (floor_of(ot.tz) == here) {
                rows[gy][gx] = c;
            } else if (n_others < 16 && c != '+' && c != '/') {
                others << (n_others++ ? ",{" : "{") << json_str("name", name) << ',' << json_int("tx", ot.tx) << ','
                       << json_int("ty", ot.ty) << ',' << json_int("tz", ot.tz) << ','
                       << json_bool("above", floor_of(ot.tz) > here) << '}';
            }
		};
		for (Game_object* obj : objs) {
			if (!obj || obj->as_actor()) {
				continue;
			}
			const Shape_info& info = obj->get_info();
			const std::string low  = lower_name(obj);
			if (info.is_door()) {
				put(obj, low, LLM_agent::door_is_closed(obj) ? '+' : '/');
			} else if (low.empty()) {
				continue;
			} else if (leads_up_or_down(low)) {
				int        gx;
				int        gy;
				Tile_coord ot = obj->get_tile();
				if (cell(ot.tx, ot.ty, gx, gy)) {
					rows[gy][gx] = 'E';
				}
			} else if (low.find("portcullis") != std::string::npos || low.find("gateway") != std::string::npos
					   || (low.find("gate") != std::string::npos && low.find("fence") == std::string::npos)) {
				put(obj, low, 'G');
			} else if (info.is_body_shape()) {
				put(obj, low, obj->as_container() ? 'b' : 'x');
			} else if (info.get_shape_class() == Shape_info::container) {
				put(obj, low, 'n');
			} else if (!obstacle_kind(low, info) && obj->is_dragable()) {
				put(obj, low, '*');
			}
		}
		std::vector<Actor*> npcs;
		gwin->get_nearby_npcs(npcs);
		for (Actor* npc : npcs) {
			if (npc && npc != av) {
				put(npc, person_name(npc),
					npc->is_dead() ? (npc->as_container() ? 'b' : 'x') : npc->get_party_id() >= 0 ? 'C' : '&');
			}
		}
		rows[ry][rx] = '@';
		std::string grid;
		for (const std::string& r : rows) {
			grid += (grid.empty() ? "" : "\n") + r;
		}
		std::ostringstream os;
		os << "{\"ok\":true," << json_int("tx0", tile(0, 0, 0).tx) << ',' << json_int("ty0", tile(0, 0, 0).ty) << ','
		   << json_int("tz", at.tz) << ',' << json_str("grid", grid) << ",\"stairs\":[" << stairs.str()
		   << "],\"solid\":{";
		bool first_solid = true;
		for (const auto& [name, n] : solid) {
			os << (first_solid ? "\"" : ",\"") << json_escape(name) << "\":" << n;
			first_solid = false;
		}
		os << "},\"ways_out\":[" << ways.str() << "],\"shut\":{" << shut.str() << "},\"other_floors\":[" << others.str()
		   << "]}";
		return os.str();
	}

	// The country, in squares of 8 by 8 tiles. 'seen' has a '1' for each square
	// the agent has laid eyes on; of the others nothing is told. For each: what
	// the land is, whether one can walk there from here over land that has been
	// seen; and where such a walk comes to the edge of what has been.
	std::string survey_land(Actor* av, int x0, int y0, int w, int h, const std::string& seen) {
		constexpr int      side = 8;
		Game_window* const gwin = Game_window::get_instance();
		Game_map* const    gmap = gwin->get_map();
		const Tile_coord   at   = av->get_tile();
		const int          tw   = w * side;
		const int          th   = h * side;
		const int          flags = av->get_type_flags();
		const auto known = [&](int tx, int ty) {
			return tx >= 0 && ty >= 0 && tx < tw && ty < th && seen[(ty / side) * w + tx / side] == '1';
		};
		std::vector<char> land(tw * th, 0);
		std::set<std::pair<int, int>> chunks;
		for (int i = 0; i < w * h; ++i) {
			if (seen[i] == '1') {
				chunks.emplace(
						(x0 + (i % w) * side) / c_tiles_per_chunk, (y0 + (i / w) * side) / c_tiles_per_chunk);
			}
		}
		for (const auto& [cx, cy] : chunks) {
			if (cx < 0 || cy < 0 || cx >= c_num_chunks || cy >= c_num_chunks) {
				continue;
			}
			gmap->ensure_chunk_read(cx, cy);
			Map_chunk* const ch = gmap->get_chunk(cx, cy);
			ch->setup_cache();
			const int bx = cx * c_tiles_per_chunk - x0;
			const int by = cy * c_tiles_per_chunk - y0;
			for (int y = 0; y < c_tiles_per_chunk; ++y) {
				for (int x = 0; x < c_tiles_per_chunk; ++x) {
					if (!known(bx + x, by + y) || land[(by + y) * tw + bx + x]) {
						continue;
					}
					const ShapeID     flat = ch->get_flat(x, y);
					const char* const nm   = flat.get_shapenum() >= 0 ? get_item_name(flat.get_shapenum()) : nullptr;
					const std::string name(nm ? nm : "");
					char&             c = land[(by + y) * tw + bx + x];
					if (flat.get_info().is_water()) {
						c = '~';
					} else if (name == "cobblestone" || name == "sidewalk" || name == "rut" || name == "dirt"
							   || name.find("road") != std::string::npos || name.find("path") != std::string::npos) {
						c = '-';
					} else if (name.find("swamp") != std::string::npos) {
						c = '%';
					}
				}
			}
			Object_iterator it(ch->get_objects());
			Game_object*    obj;
			while ((obj = it.get_next()) != nullptr) {
				if (obj->as_actor() || obj->get_lift() > 4) {
					continue;
				}
				const Shape_info& info = obj->get_info();
				const char        kind = obstacle_kind(lower_name(obj), info);
				if (kind != '^') {
					continue;
				}
				const Tile_coord ot = obj->get_tile();
				const int        fr = obj->get_framenum();
				for (int y = 0; y < info.get_3d_ytiles(fr); ++y) {
					for (int x = 0; x < info.get_3d_xtiles(fr); ++x) {
						if (known(ot.tx - x - x0, ot.ty - y - y0)) {
							land[(ot.ty - y - y0) * tw + ot.tx - x - x0] = '^';
						}
					}
				}
			}
		}
		// Walk all of it, through doors as well (a goto opens them).
		std::vector<unsigned char>                        been(tw * th, 0);    // One bit to a floor.
		std::deque<std::pair<int, int>>                   queue;
		std::set<std::pair<int, int>>                     edge;    // Last squares before the unseen.
		std::ostringstream                                beyond;
		const int                                         start = (at.ty - y0) * tw + at.tx - x0;
		bool                                              cut   = false;
		const auto                                        bit   = [](int tz) {
            return static_cast<unsigned char>(1 << std::clamp(floor_of(tz) + 2, 0, 7));
		};
		if (known(at.tx - x0, at.ty - y0)) {
			been[start] = bit(at.tz);
			queue.emplace_back(start, at.tz);
		}
		while (!queue.empty()) {
			const auto [c, tz] = queue.front();
			queue.pop_front();
			for (int d = 0; d < 4; ++d) {
				const int tx = c % tw + step_x[d];
				const int ty = c / tw + step_y[d];
				if (x0 + tx < 0 || y0 + ty < 0 || x0 + tx >= c_num_tiles || y0 + ty >= c_num_tiles) {
					continue;
				}
				const bool in = known(tx, ty);
				if (in && (been[ty * tw + tx] & bit(tz))) {
					continue;
				}
				if (!in && edge.count({(c % tw) / side, (c / tw) / side})) {
					continue;
				}
				gmap->ensure_chunk_read((x0 + tx) / c_tiles_per_chunk, (y0 + ty) / c_tiles_per_chunk);
				Tile_coord       to(x0 + tx, y0 + ty, tz);
				const Tile_coord from(x0 + c % tw, y0 + c / tw, tz);
				if (!can_step(av, from, to, flags)) {
					Game_object* const door = Game_object::find_blocking(Tile_coord(x0 + tx, y0 + ty, tz));
					if (!door || !door->get_info().is_door()) {
						continue;
					}
					to = Tile_coord(x0 + tx, y0 + ty, tz);
				}
				if (!in) {
					if (tx < 0 || ty < 0 || tx >= tw || ty >= th) {
						cut = true;    // Off the map drawn, not off what is known.
						continue;
					}
					edge.emplace((c % tw) / side, (c / tw) / side);
					beyond << (edge.size() > 1 ? ",[" : "[") << from.tx << ',' << from.ty << ",\""
						   << "nesw"[d] << "\"]";
					continue;
				}
				if (been[ty * tw + tx] & bit(to.tz)) {
					continue;
				}
				been[ty * tw + tx] |= bit(to.tz);
				queue.emplace_back(ty * tw + tx, to.tz);
			}
		}
		std::string what(w * h, ' ');
		std::string walk(w * h, '0');
		for (int i = 0; i < w * h; ++i) {
			if (seen[i] != '1') {
				continue;
			}
			int n[128] = {0};
			for (int t = 0; t < side * side; ++t) {
				const int p = ((i / w) * side + t / side) * tw + (i % w) * side + t % side;
				++n[static_cast<int>(land[p]) & 127];
				if (been[p]) {
					walk[i] = '1';
				}
			}
			what[i] = n['^'] >= 20  ? '^'
					  : n['~'] >= 32 ? '~'
					  : n['%'] >= 20 ? '%'
					  : n['-'] >= 16 ? '-'
									 : '.';
		}
		std::ostringstream os;
		os << "{\"ok\":true," << json_str("land", what) << ',' << json_str("walk", walk) << ",\"beyond\":["
		   << beyond.str() << "]," << json_bool("off_map", cut) << '}';
		return os.str();
	}

	// ------------------------------------------------------------------
	//  Synthetic input injection (mirrors android/TouchUI_Android.cc).
	// ------------------------------------------------------------------

	void push_key(SDL_Keycode key) {
		SDL_Event event = {};
		event.key.key   = key;
		event.type      = SDL_EVENT_KEY_DOWN;
		SDL_PushEvent(&event);
		event.type = SDL_EVENT_KEY_UP;
		SDL_PushEvent(&event);
	}

	// Map a friendly key name to an SDL keycode.  Returns 0 if unknown.
	SDL_Keycode keycode_for(const string& name) {
		if (name.size() == 1) {
			const unsigned char c = static_cast<unsigned char>(name[0]);
			if (std::isalnum(c)) {
				return static_cast<SDL_Keycode>(std::tolower(c));
			}
		}
		if (name == "space") {
			return SDLK_SPACE;
		}
		if (name == "escape" || name == "esc") {
			return SDLK_ESCAPE;
		}
		if (name == "return" || name == "enter") {
			return SDLK_RETURN;
		}
		return 0;
	}

}    // namespace

// Shared A* node budget for one agent goto ACTION. The goto handler can run
// dozens of pathfind attempts (direct + up to ~54 waypoint probes); a per-search
// cap still lets the aggregate hog the main thread for seconds. So this is a
// budget DECREMENTED across all searches within a single goto, hard-stopping
// once exhausted. -1 means unbounded (all normal game/NPC pathfinding).
// Main-thread only (all pathfinding runs on the main thread).
long g_pathfind_budget = -1;

// May an agent goto lead through a swamp? Only when it asks to, or is in one.
bool g_may_wade = false;

// The same for caltrops, fire and the like.
bool g_may_tread = false;

// How often the party was moved at a stroke, and the last time from where to where.
static int        g_teleports = 0;
static Tile_coord g_teleport_from(0, 0, 0);
static Tile_coord g_teleport_to(0, 0, 0);

void LLM_agent::note_teleport(const Tile_coord& from, const Tile_coord& to) {
	++g_teleports;
	g_teleport_from = from;
	g_teleport_to   = to;
}

// Back-compat name some code referenced; true when a budget is active.
bool g_bounded_pathfind = false;

namespace {
	// RAII: give the whole agent goto a fixed total node budget, always reset.
	struct Bounded_pathfind_guard {
		Bounded_pathfind_guard() {
			g_pathfind_budget  = 30000;    // total nodes across all searches
			g_bounded_pathfind = true;
		}

		~Bounded_pathfind_guard() {
			g_pathfind_budget  = -1;
			g_bounded_pathfind = false;
		}
	};
}    // namespace

namespace LLM_agent {

	// Most recent sign/plaque text, populated by the usecode display_runes
	// intrinsic (via LLM_agent_set_last_sign_text) when a sign is shown, so the
	// "read" action can return it even though the sign gump is modal and
	// auto-dismissed.
	std::string g_llm_last_sign_text;
	// Text that came up only after "read" had been answered (a companion spoke
	// first), counted so the client can tell a new one.
	std::string g_llm_late_text;
	std::string g_llm_late_target;
	// Time held for the agent (see agent.h).
	bool   g_hold_armed   = false;
	bool   g_held         = false;
	bool   g_hold_due     = false;
	std::string g_hold_why;
	uint32 g_last_contact = 0;

	int         g_llm_late_count = 0;

	// A far-off place on screen (orrery viewer, crystal ball): when to put it away.
	Uint64 g_llm_view_until = 0;
	// The map the avatar is holding up: open flag, the picture taken of it,
	// and the object whose activation was put off until the reply was sent.
	bool         g_llm_map_open = false;
	std::string  g_llm_map_shot;
	Game_object* g_llm_deferred_use = nullptr;

	string screenshot();    // fwd decl (defined after handle_request)

	// Name to show for an object. A dead person's body keeps who it was
	// ("body of Inamo"); plain get_name() said just "body", so the agent
	// couldn't tell the murdered gargoyle from any other corpse.
	// What kind of creature leaves a body of this shape/frame ("gargoyle"),
	// from each creature shape's own body entry. "" when ambiguous.
	std::string body_kind(int shape, int frame) {
		static std::map<std::pair<int, int>, std::set<std::string>> kinds;
		if (kinds.empty()) {
			const int n = get_num_item_names();
			for (int sh = 0; sh < n && sh < 1024; ++sh) {
				const Shape_info& info = ShapeID::get_info(sh);
				const auto cls = info.get_shape_class();
				if (cls != Shape_info::human && cls != Shape_info::monster) {
					continue;
				}
				const char* nm = get_item_name(sh);
				if (nm && *nm) {
					kinds[{info.get_body_shape(), info.get_body_frame()}].insert(nm);
				}
			}
			kinds[{-1, -1}];    // mark built even if nothing matched
		}
		auto it = kinds.find({shape, frame});
		if (it == kinds.end() || it->second.empty()) {
			return std::string();
		}
		if (it->second.size() == 1) {
			return *it->second.begin();
		}
		// Several creatures share this body ("gargoyle", "winged gargoyle"):
		// if one name is part of all the others, that is what it is; else
		// offer the (few) candidates rather than a bare "body".
		for (const auto& cand : it->second) {
			bool all = true;
			for (const auto& other : it->second) {
				if (other.find(cand) == std::string::npos) {
					all = false;
					break;
				}
			}
			if (all) {
				return cand;
			}
		}
		if (it->second.size() <= 3) {
			std::string joined;
			for (const auto& nm : it->second) {
				joined += (joined.empty() ? "" : " or ") + nm;
			}
			return joined;
		}
		return std::string();
	}

	// Is this door closed? Exult's is_closed_door() asks whether the tiles at
	// both ends of the door's footprint are occupied (wall when it is shut;
	// the open passage when it has swung open). But "occupied" counts PEOPLE:
	// standing in an open doorway made it read closed. Someone standing on
	// one of those tiles proves it is floor, i.e. the door is open.
	// Is it only branches that hang over this spot? Every tall tree counted as
	// a roof, so whoever kept under the trees was never told of at all.
	bool only_branches_over(const Tile_coord& t, int height) {
		Game_object_vector above;
		Game_object::find_nearby(above, Tile_coord(t.tx, t.ty, height), -1, 10, 128);
		bool branches = false;
		for (Game_object* obj : above) {
			if (!obj || obj->as_actor() || !obj->get_footprint().has_world_point(t.tx, t.ty)) {
				continue;
			}
			const Shape_info& info = obj->get_info();
			const int         base = obj->get_lift();
			if (base > height || base + info.get_3d_height() <= height) {
				continue;
			}
			const std::string low = lower_name(obj);
			if (info.get_shape_class() == Shape_info::building || obstacle_kind(low, info) == '^') {
				return false;
			}
			branches = branches || low.find("tree") != std::string::npos || low.find("evergreen") != std::string::npos;
		}
		return branches;
	}

	// Can the player see this person? Exult draws roofs over every building
	// while the avatar is outdoors, so someone under a roof is not on screen
	// (the agent talked to the Mayor through the town hall wall from 14 tiles
	// away). Once the avatar is indoors the roofs come off. Companions are
	// always known.
	bool npc_out_of_sight(Actor* npc) {
		Game_window* gwin = Game_window::get_instance();
		if (!gwin || !npc || gwin->is_main_actor_inside()
			|| npc->get_flag(Obj_flags::in_party)) {
			return false;
		}
		Map_chunk* chunk = npc->get_chunk();
		if (!chunk) {
			return false;
		}
		const Tile_coord t = npc->get_tile();
		const int cover = chunk->is_roof(t.tx % c_tiles_per_chunk, t.ty % c_tiles_per_chunk, t.tz);
		if (cover >= 31 || only_branches_over(t, cover)) {
			return false;
		}
		// Under cover, but still in plain view through an open door or arch
		// (the gate guard stands under the gatehouse): a clear straight line
		// to them means you can see them.
		Actor* av = gwin->get_main_actor();
		return !(av && Fast_pathfinder_client::is_straight_path(av, npc));
	}

	bool door_is_closed(Game_object* obj) {
		if (!obj || !obj->is_closed_door()) {
			return false;
		}
		const Shape_info& info  = obj->get_info();
		const int         frame = obj->get_framenum();
		const int         xt    = info.get_3d_xtiles(frame);
		const int         yt    = info.get_3d_ytiles(frame);
		const Tile_coord  d     = obj->get_tile();
		Tile_coord        before;
		Tile_coord        after;
		if (xt > yt) {
			before = d + Tile_coord(-xt, 0, 0);
			after  = d + Tile_coord(1, 0, 0);
		} else {
			before = d + Tile_coord(0, -yt, 0);
			after  = d + Tile_coord(0, 1, 0);
		}
		Actor_vector actors;
		Game_object::find_nearby_actors(actors, d, c_any_shapenum, 4);
		for (Actor* a : actors) {
			if (!a) {
				continue;
			}
			const Tile_coord t = a->get_tile();
			if ((t.tx == before.tx && t.ty == before.ty)
				|| (t.tx == after.tx && t.ty == after.ty)) {
				return false;
			}
		}
		return true;
	}

	std::string agent_obj_name(Game_object* obj) {
		const int npc_num = obj ? obj->get_live_npc_num() : -1;
		if (npc_num > 0) {
			Game_window* gwin = Game_window::get_instance();
			Actor*       npc  = gwin ? gwin->get_npc(npc_num) : nullptr;
			if (npc && !npc->get_npc_name().empty()) {
				return "body of " + npc->get_npc_name();
			}
		}
		// A placed corpse (not a dead NPC) at least says what it was.
		if (obj && obj->get_info().is_body_shape()) {
			const std::string kind = body_kind(obj->get_shapenum(), obj->get_framenum());
			if (!kind.empty()) {
				return kind + " body";
			}
		}
		return obj ? obj->get_name() : std::string();
	}

	// Put a picked-up item in the backpack. Actor::add() fills empty
	// equipment slots first, so the key went into a hand, gold coins became
	// the "weapon" and a medallion an amulet - none of it under "carrying".
	bool put_in_pack(Actor* av, Game_object* item) {
		Game_object* bp = av->get_readied(backpack);
		Container_game_object* pack = bp ? bp->as_container() : nullptr;
		if (pack && pack->add(item, false, true)) {
			return true;
		}
		return av->add(item, false, true);
	}

	// The spells of the Black Gate, by number (circle * 8 + place), and
	// whether the spell asks "on whom or where?".
	struct Spell_name {
		const char* name;
		bool        aimed;
	};

	const Spell_name spell_names[72] = {
			{"Awaken", true},          {"Weather", false},      {"Douse", true},         {"Fireworks", false},
			{"Glimmer", false},        {"Help", false},         {"Ignite", true},        {"Thunder", false},
			{"Create Food", false},    {"Cure", true},          {"Detect Trap", false},  {"Great Douse", false},
			{"Great Ignite", false},   {"Light", false},        {"Locate", false},       {"Awaken All", false},
			{"Destroy Trap", true},    {"Enchant", true},       {"Fire Blast", true},    {"Great Light", false},
			{"Mass Cure", false},      {"Protection", true},    {"Telekinesis", true},   {"Wizard Eye", false},
			{"Curse", true},           {"Heal", true},          {"Swarm", false},        {"Protect All", false},
			{"Paralyze", true},        {"Peer", false},         {"Poison", true},        {"Sleep", true},
			{"Conjure", false},        {"Lightning", true},     {"Mark", true},          {"Mass Curse", false},
			{"Recall", true},          {"Reveal", false},       {"Seance", false},       {"Unlock Magic", true},
			{"Charm", true},           {"Dance", false},        {"Dispel Field", true},  {"Explosion", true},
			{"Great Heal", true},      {"Invisibility", true},  {"Fire Field", true},    {"Mass Sleep", false},
			{"Cause Fear", false},     {"Clone", true},         {"Fire Ring", true},     {"Flame Strike", false},
			{"Magic Storm", false},    {"Poison Field", true},  {"Sleep Field", true},   {"Tremor", false},
			{"Create Gold", true},     {"Death Bolt", true},    {"Delayed Blast", true}, {"Energy Field", true},
			{"Energy Mist", true},     {"Mass Charm", false},   {"Mass Might", false},   {"Restoration", false},
			{"Armageddon", false},     {"Death Vortex", true},  {"Mass Death", false},   {"Invisibility All", false},
			{"Resurrect", true},       {"Summon", false},       {"Swordstrike", true},   {"Time Stop", false}};

	const char* const reagent_names[8] = {"black pearl",   "blood moss", "nightshade",  "mandrake root",
										  "garlic", "ginseng",    "spider silk", "sulfurous ash"};

	Spellbook_object* carried_spellbook(Actor* av) {
		Game_object_vector things;
		av->get_objects(things, c_any_shapenum, c_any_qual, c_any_framenum);
		for (Game_object* it : things) {
			if (it->as_spellbook()) {
				return it->as_spellbook();
			}
		}
		return nullptr;
	}

	std::string reagents_of(Spellbook_object* book, int spell, Actor* only_missing = nullptr) {
		std::string list;
		for (int r = 0; r < 8; r++) {
			if ((book->get_reagents(spell) & (1 << r))
				&& (!only_missing || only_missing->count_objects(842, c_any_qual, r) == 0)) {
				list += (list.empty() ? "" : ", ") + std::string(reagent_names[r]);
			}
		}
		return list;
	}

	// How often a spell can still be cast with the reagents carried; -1 for one
	// that takes none.
	int reagents_for(Actor* av, Spellbook_object* book, int spell) {
		int least = -1;
		for (int r = 0; r < 8; r++) {
			if ((book->get_reagents(spell) & (1 << r)) && !book->has_ring(av)) {
				const int have = av->count_objects(842, c_any_qual, r);
				least          = least < 0 ? have : std::min(least, have);
			}
		}
		return least;
	}

	// What a weapon does, as the engine works out a hit: the most its own roll
	// adds to the blow (with the ammunition's, when that is given), the kind of
	// damage, what else it does to whoever it wounds, and the hands it takes.
	std::string weapon_facts(const Shape_info& info, const Weapon_info* winf, const Ammo_info* ainf) {
		int damage = winf->get_damage();
		int powers = winf->get_powers();
		int type   = winf->get_damage_type();
		if (ainf) {
			damage += ainf->get_damage();
			powers |= ainf->get_powers();
			if (ainf->get_damage_type() != Weapon_data::normal_damage) {
				type = ainf->get_damage_type();
			}
		}
		std::string does;
		const auto  add = [&does](bool so, const char* what) {
            if (so) {
                does += (does.empty() ? "" : ", ") + std::string(what);
            }
		};
		add(type == Weapon_data::fire_damage, "fire");
		add(type == Weapon_data::magic_damage, "magic");
		add(type == Weapon_data::lightning_damage, "lightning");
		add(type == Weapon_data::ethereal_damage, "ethereal");
		add(type == Weapon_data::sonic_damage, "sonic");
		add((powers & Weapon_data::poison) != 0, "can poison");
		add((powers & Weapon_data::sleep) != 0, "can put to sleep");
		add((powers & Weapon_data::charm) != 0, "can charm");
		add((powers & Weapon_data::curse) != 0, "can curse");
		add((powers & Weapon_data::paralyze) != 0, "can paralyze");
		add((powers & Weapon_data::magebane) != 0, "drains mana");
		add(winf->explodes() || (ainf && ainf->explodes()),
			"explodes and hurts everyone near, friends too");
		add(winf->autohits() || (ainf && ainf->autohits()), "always hits");
		add(winf->lucky() || (ainf && ainf->lucky()), "hits more easily");
		add(winf->returns(), "comes back when thrown");
		const int spot = info.get_ready_type();
		return json_int("damage", damage) + "," + json_bool("two_hands", spot == both_hands) + "," + json_str("does", does);
	}

	// The weapons somebody carries, in hand or pack, each kind once.
	std::string weapons_carried(Actor* who) {
		Game_object_vector things;
		who->get_objects(things, c_any_shapenum, c_any_qual, c_any_framenum);
		std::set<std::string> told;
		std::ostringstream    os;
		for (Game_object* it : things) {
			const Weapon_info* const winf = it ? it->get_info().get_weapon_info() : nullptr;
			const int                spot = it ? it->get_info().get_ready_type() : -1;
			if (!winf || winf->get_damage() <= 0 || (spot != lhand && spot != rhand && spot != both_hands)
				|| !told.insert(it->get_name()).second) {
				continue;
			}
			const int uses = winf->get_uses();
			os << (told.size() > 1 ? ",{" : "{") << json_str("name", it->get_name()) << ','
			   << json_str("kind", uses == Weapon_info::ranged ? "ranged" : uses == Weapon_info::melee ? "melee" : "thrown")
			   << ',' << json_int("range", who->get_effective_range(winf)) << ','
			   << weapon_facts(it->get_info(), winf, nullptr) << '}';
		}
		return "[" + os.str() + "]";
	}

	// What somebody fights with: the weapon, how it is used, how far it reaches,
	// and what there is to shoot or throw.
	std::string weapon_of(Actor* who) {
		int                      points = 0;
		int                      shape  = -1;
		Game_object*             obj    = nullptr;
		const Weapon_info* const winf   = who->get_weapon(points, shape, obj);
		std::ostringstream       os;
		os << "{" << json_str("name", winf && obj ? obj->get_name() : "bare hands") << ',';
		const int uses = winf ? winf->get_uses() : static_cast<int>(Weapon_info::melee);
		os << json_str("kind", uses == Weapon_info::ranged ? "ranged" : uses == Weapon_info::melee ? "melee" : "thrown")
		   << ',' << json_int("range", who->get_effective_range(winf));
		if (winf && obj) {
			Game_object* const shot = who->get_readied(quiver);
			const bool         fits = shot && winf->get_ammo_consumed() >= 0
							  && In_ammo_family(shot->get_shapenum(), winf->get_ammo_consumed());
			os << ',' << weapon_facts(obj->get_info(), winf, fits ? shot->get_info().get_ammo_info() : nullptr);
		}
		const int family = winf ? winf->get_ammo_consumed() : -1;
		if (winf && (family >= 0 || uses == Weapon_info::poor_thrown || uses == Weapon_info::good_thrown)) {
			std::map<std::string, int> shots;
			Game_object_vector         things;
			who->get_objects(things, c_any_shapenum, c_any_qual, c_any_framenum);
			for (Game_object* o : things) {
				if (o && (family >= 0 ? In_ammo_family(o->get_shapenum(), family) : o->get_shapenum() == shape)) {
					const std::string full = o->get_name();    // "30 magic arrows"
					const size_t      word = full.find_first_not_of("0123456789 ");
					std::string       kind = word == std::string::npos ? full : full.substr(word);
					const Ammo_info* const ainf = o->get_info().get_ammo_info();
					if (family >= 0 && ainf && ainf->explodes()) {
						kind += " that explode and hurt everyone near, friends too";
					}
					shots[kind] += std::max(1, o->get_quantity());
				}
			}
			os << ",\"shots\":{";
			bool first = true;
			for (const auto& [name, n] : shots) {
				os << (first ? "\"" : ",\"") << json_escape(name) << "\":" << n;
				first = false;
			}
			os << '}';
		}
		os << '}';
		return os.str();
	}

	// Why a spell in the book can't be cast now; "" if it can.
	std::string why_not_cast(Actor* av, Spellbook_object* book, int spell) {
		const int circle = spell / 8;
		if (av->get_level() < circle) {
			return "needs level " + std::to_string(circle) + ", you are level " + std::to_string(av->get_level());
		}
		if (av->get_property(Actor::mana) < circle) {
			return "needs " + std::to_string(circle) + " mana, you have "
				   + std::to_string(av->get_property(Actor::mana));
		}
		const std::string gone = book->has_ring(av) ? "" : reagents_of(book, spell, av);
		return gone.empty() ? "" : "no " + gone;
	}

	// Why the last thing could not be picked up: weight, or no room.
	std::string why_not_carried(Actor* av, Game_object* item) {
		const int have = av->get_weight() / 10;
		const int most = av->get_max_weight();
		const int more = item->get_weight() / 10;
		const std::string carries = av == Game_window::get_instance()->get_main_actor() ? "you carry " : person_name(av) + " carries ";
		if (most > 0 && have + more > most) {
			return "too heavy - " + carries + std::to_string(have) + " of "
				   + std::to_string(most) + " stones";
		}
		return "no room left in pack or hands (" + carries + std::to_string(have)
			   + " of " + std::to_string(most) + " stones)";
	}

	// A left click in the corner: puts away whatever waits for one.
	void push_click() {
		SDL_Event ev     = {};
		ev.type          = SDL_EVENT_MOUSE_BUTTON_DOWN;
		ev.button.button = SDL_BUTTON_LEFT;
		ev.button.x      = 10;
		ev.button.y      = 10;
		SDL_PushEvent(&ev);
		ev.type = SDL_EVENT_MOUSE_BUTTON_UP;
		SDL_PushEvent(&ev);
	}

	std::string lower(std::string s) {
		std::transform(s.begin(), s.end(), s.begin(), ::tolower);
		return s;
	}

	bool is_locked_box(Game_object* obj) {
		return obj && obj->as_container() && lower(obj->get_name()).find("locked") != std::string::npos;
	}

	// All that a hand can reach in there: into bags and chests within it, but
	// not through the lid of a locked one.
	void within_reach_in(Container_game_object* box, Game_object_vector& out) {
		Object_iterator it(box->get_objects());
		Game_object*    obj;
		while ((obj = it.get_next()) != nullptr) {
			out.push_back(obj);
			if (Container_game_object* const bag = obj->as_container(); bag && !is_locked_box(obj)) {
				within_reach_in(bag, out);
			}
		}
	}

	// "chest (holding: 3 gold coins, a key)", for a list of what lies in a body.
	std::string told_with_contents(Game_object* obj, int depth = 0) {
		std::string name = obj->get_name();
		Container_game_object* const bag = obj->as_container();
		if (!bag || depth > 3) {
			return name;
		}
		if (is_locked_box(obj)) {
			return name + " (shut: unlock it, or take it out and break it with attack)";
		}
		std::string     in;
		Object_iterator it(bag->get_objects());
		Game_object*    thing;
		while ((thing = it.get_next()) != nullptr) {
			in += (in.empty() ? "" : ", ") + told_with_contents(thing, depth + 1);
		}
		return name + (in.empty() ? " (empty)" : " (holding: " + in + ")");
	}

	// What a container holds, like things together, bags within bags.
	std::string held_in(Container_game_object* box, int depth = 0) {
		std::vector<std::pair<std::string, int>> plain;
		std::string                              bags;
		Object_iterator                          it(box->get_objects());
		Game_object*                             obj;
		while ((obj = it.get_next()) != nullptr) {
			const std::string nm = obj->get_name();
			if (nm.empty()) {
				continue;
			}
			Container_game_object* const bag = obj->as_container();
			if (bag && depth < 4 && bag->get_objects().get_first()) {
				bags += (bags.empty() ? "" : ",") + ("{" + json_str("bag", nm)) + ",\"holds\":" + held_in(bag, depth + 1) + "}";
				continue;
			}
			auto same = std::find_if(plain.begin(), plain.end(), [&](const auto& e) {
				return e.first == nm;
			});
			if (same != plain.end()) {
				same->second++;
			} else {
				plain.emplace_back(nm, 1);
			}
		}
		std::string out = "[";
		for (const auto& [nm, n] : plain) {
			out += (out.size() > 1 ? ",\"" : "\"") + json_escape(nm) + (n > 1 ? " x" + std::to_string(n) : "") + "\"";
		}
		return out + (out.size() > 1 && !bags.empty() ? "," : "") + bags + "]";
	}

	// The page a player opens on anyone in the party: numbers, gear and pack.
	std::string sheet_of(Actor* who) {
		static const struct {
			int         slot;
			const char* name;
		} slots[] = {
				{       head,        "head"},
				{     amulet,      "amulet"},
				{   earrings,        "ears"},
				{      cloak,       "cloak"},
				{      torso,       "torso"},
				{      lhand,      "weapon"},
				{      rhand, "shield/hand"},
				{     quiver,      "quiver"},
				{     gloves,      "gloves"},
				{    lfinger,        "ring"},
				{    rfinger,  "other ring"},
				{       belt,        "belt"},
				{    back_2h,        "back"},
				{back_shield, "back shield"},
				{       legs,        "legs"},
				{       feet,        "feet"},
				{   backpack,    "backpack"}
        };
		std::ostringstream os;
		os << '{' << json_str("name", person_name(who)) << ",\"stats\":{" << json_int("level", who->get_level()) << ','
		   << json_int("experience", who->get_property(Actor::exp)) << ',' << json_int("hp", who->get_property(Actor::health)) << ','
		   << json_int("strength", who->get_property(Actor::strength)) << ','
		   << json_int("dexterity", who->get_property(Actor::dexterity)) << ','
		   << json_int("intelligence", who->get_property(Actor::intelligence)) << ','
		   << json_int("combat", who->get_property(Actor::combat)) << ',' << json_int("magic", who->get_property(Actor::magic))
		   << ',' << json_int("mana", who->get_property(Actor::mana)) << ','
		   << json_int("food", who->get_property(Actor::food_level)) << ','
		   << json_int("training_points", who->get_property(Actor::training)) << "},\"worn\":{";
		bool        first = true;
		std::string more;    // A bag in the hand or on the belt holds things too.
		for (const auto& sl : slots) {
			Game_object* const it = who->get_readied(sl.slot);
			if (!it || it->get_name().empty()) {
				continue;
			}
			os << (first ? "" : ",") << json_str(sl.name, it->get_name());
			first = false;
			if (Container_game_object* const bag = sl.slot != backpack ? it->as_container() : nullptr) {
				more += (more.empty() ? "{" : ",{") + json_str("bag", it->get_name()) + ",\"holds\":" + held_in(bag) + "}";
			}
		}
		Game_object* const bp   = who->get_readied(backpack);
		std::string        held = bp && bp->as_container() ? held_in(bp->as_container()) : "[]";
		if (!more.empty()) {
			held.insert(held.size() - 1, (held.size() > 2 ? "," : "") + more);
		}
		os << "},\"has_pack\":" << (bp ? "true" : "false") << ",\"carried\":" << held << '}';
		return os.str();
	}

	// What someone takes off: into their pack, or into the Avatar's if they have
	// none. Without one it went straight back into the empty hand.
	bool stow(Actor* who, Game_object* item) {
		Actor* const lead = Game_window::get_instance()->get_main_actor();
		return put_in_pack(who->get_readied(backpack) ? who : lead, item);
	}

	// Something this person wears, wields or carries, bags included. An exact
	// name wins over a partial one.
	// With spare_first, what lies in the pack goes before what is worn: "drop
	// the chain armour" took it off the Avatar's back, the spare one stayed.
	// A name without the count or article the game puts in front: "2 burst
	// arrows" -> "burst arrows", "a garlic" -> "garlic". Lower case.
	std::string bare_name(const std::string& name) {
		std::string l = lower(name);
		size_t      i = 0;
		while (i < l.size() && std::isdigit(static_cast<unsigned char>(l[i]))) {
			++i;
		}
		if (i > 0 && i < l.size() && l[i] == ' ') {
			return l.substr(i + 1);
		}
		for (const char* art : {"a ", "an "}) {
			if (l.rfind(art, 0) == 0) {
				return l.substr(std::strlen(art));
			}
		}
		return l;
	}

	Game_object* carried_item(Actor* who, const std::string& wanted, bool spare_first = false) {
		Game_object*                        partial = nullptr;
		Game_object*                        worn    = nullptr;
		std::vector<Container_game_object*> todo{who};
		while (!todo.empty()) {
			Container_game_object* c = todo.back();
			todo.pop_back();
			Object_iterator it(c->get_objects());
			Game_object*    inner;
			while ((inner = it.get_next()) != nullptr) {
				const std::string nm = lower(inner->get_name());
				if (spare_first && c == who) {
					if (!worn && !nm.empty() && nm.find(wanted) != std::string::npos) {
						worn = inner;
					}
				} else if (nm == wanted || bare_name(nm) == bare_name(wanted)) {
					return inner;
				} else if (!partial && !nm.empty() && nm.find(wanted) != std::string::npos) {
					partial = inner;
				}
				if (Container_game_object* bag = inner->as_container()) {
					todo.push_back(bag);
				}
			}
		}
		return partial ? partial : worn;
	}

	// Things that do not pile up, like mutton, go over one by one until as many
	// have gone as were asked for. Says how many went, when more than one was.
	// After the first pile of something went over, the rest of "count": from
	// any other pile of the same kind ("bolt" alone, then "36 bolts"), a pile
	// split if it holds more than is still wanted.
	std::string more_of(Actor* from, Actor* to, Game_object* first, long asked) {
		if (asked <= 1 || !first) {
			return "";
		}
		const int shape = first->get_shapenum();
		long      gone  = std::max(1, first->get_quantity());
		while (gone < asked) {
			Game_object_vector piles;
			from->get_objects(piles, shape, c_any_qual, c_any_framenum);
			Game_object* next = nullptr;
			for (Game_object* o : piles) {
				if (o && o != first && !o->as_container()) {
					next = o;
					break;
				}
			}
			if (!next) {
				break;
			}
			const long q    = std::max(1, next->get_quantity());
			const long need = asked - gone;
			if (q > need) {
				Game_object_shared part = Game_window::get_instance()->get_map()->create_ireg_object(
						shape, next->get_framenum());
				part->set_flag(Obj_flags::okay_to_take);
				part->modify_quantity(static_cast<int>(need) - 1);
				if (!put_in_pack(to, part.get())) {
					break;
				}
				next->modify_quantity(-static_cast<int>(need));
				gone += need;
				break;
			}
			Game_object_shared keep;
			next->remove_this(&keep);
			if (!put_in_pack(to, next)) {
				from->add(next, true);
				break;
			}
			gone += q;
		}
		return "," + json_int("count", static_cast<int>(std::min(gone, asked)));
	}


	// The companion (not the Avatar) whose name contains this.
	Actor* companion(Game_window* gwin, const std::string& wanted) {
		Actor*    list[16];
		const int cnt = gwin->get_party(list, 0);
		for (int i = 0; i < cnt; i++) {
			if (list[i] && lower(person_name(list[i])).find(wanted) != std::string::npos) {
				return list[i];
			}
		}
		return nullptr;
	}

	// A companion on screen: a player opens their pack from where he stands.
	// ------------------------------------------------------------------
	//  Sailing: the engine steers a ship only in a straight line, until it runs
	//  into something. A player looks at the coasts and steers round them.
	// ------------------------------------------------------------------
	constexpr int sea_cell = 8;                          // Tiles in a cell.
	constexpr int sea_dim  = c_num_tiles / sea_cell;     // Cells in the world.

	// Is this cell all water? (Looked up once.)
	bool sea_at(int cx, int cy) {
		static std::vector<signed char> known(sea_dim * sea_dim, -1);
		if (cx < 0 || cy < 0 || cx >= sea_dim || cy >= sea_dim) {
			return false;
		}
		signed char& k = known[cy * sea_dim + cx];
		if (k < 0) {
			constexpr int per = c_tiles_per_chunk / sea_cell;
			// Straight from the map: chunks nobody has been near aren't filled in.
			Game_map*      map = Game_window::get_instance()->get_map();
			Chunk_terrain* ch  = Game_map::get_terrain(map->get_terrain_num(cx / per, cy / per));
			k                 = 1;
			for (int y = 0; y < sea_cell && k; ++y) {
				for (int x = 0; x < sea_cell && k; ++x) {
					if (!ch->get_flat((cx % per) * sea_cell + x, (cy % per) * sea_cell + y).get_info().is_water()) {
						k = 0;
					}
				}
			}
		}
		return k != 0;
	}

	// Room for the whole ship, to turn in too?
	bool sea_room(int cx, int cy) {
		for (int y = -1; y <= 1; ++y) {
			for (int x = -1; x <= 1; ++x) {
				if (!sea_at(cx + x, cy + y)) {
					return false;
				}
			}
		}
		return true;
	}

	// The way by water from one tile to the water nearest another, as corners to
	// steer by. 'avoid': cells something was in the way in.
	std::vector<std::pair<int, int>> sea_route(
			const Tile_coord& from, const Tile_coord& to, const std::set<std::pair<int, int>>& avoid, int& off) {
		const int        sx = from.tx / sea_cell;
		const int        sy = from.ty / sea_cell;
		const int        gx = to.tx / sea_cell;
		const int        gy = to.ty / sea_cell;
		std::vector<int> cost(sea_dim * sea_dim, -1);
		std::vector<int> prev(sea_dim * sea_dim, -1);
		const auto       okay = [&](int x, int y) {
            if (avoid.count({x, y})) {
                return 0;
            }
            if (sea_room(x, y)) {
                return 1;
            }
            // Close quarters: in harbour, where we are and where we go.
            const int ds = std::max(std::abs(x - sx), std::abs(y - sy));
            const int dg = std::max(std::abs(x - gx), std::abs(y - gy));
            return (ds <= 4 || dg <= 4) && sea_at(x, y) ? 5 : 0;
		};
		using Node = std::pair<int, int>;    // Cost, cell.
		std::priority_queue<Node, std::vector<Node>, std::greater<Node>> open;
		cost[sy * sea_dim + sx] = 0;
		open.push({0, sy * sea_dim + sx});
		int  best   = -1;
		long best_d = -1;
		while (!open.empty()) {
			const Node n = open.top();
			open.pop();
			if (n.first > cost[n.second]) {
				continue;
			}
			const int  x = n.second % sea_dim;
			const int  y = n.second / sea_dim;
			const long d = static_cast<long>(x - gx) * (x - gx) + static_cast<long>(y - gy) * (y - gy);
			if (best_d < 0 || d < best_d) {
				best_d = d;
				best   = n.second;
				if (d == 0) {
					break;
				}
			}
			for (int dy = -1; dy <= 1; ++dy) {
				for (int dx = -1; dx <= 1; ++dx) {
					const int nx = x + dx;
					const int ny = y + dy;
					if ((!dx && !dy) || nx < 0 || ny < 0 || nx >= sea_dim || ny >= sea_dim) {
						continue;
					}
					const int w = okay(nx, ny);
					if (!w || (dx && dy && (!okay(x, ny) || !okay(nx, y)))) {
						continue;
					}
					const int c = n.first + w * (dx && dy ? 14 : 10);
					int&      o = cost[ny * sea_dim + nx];
					if (o < 0 || c < o) {
						o                         = c;
						prev[ny * sea_dim + nx] = n.second;
						open.push({c, ny * sea_dim + nx});
					}
				}
			}
		}
		std::vector<int> cells;
		for (int c = best; c >= 0; c = prev[c]) {
			cells.push_back(c);
		}
		std::reverse(cells.begin(), cells.end());
		// Straight over open water as far as it goes.
		const auto clear = [&](int a, int b) {
			const int x0 = a % sea_dim;
			const int y0 = a / sea_dim;
			const int dx = b % sea_dim - x0;
			const int dy = b / sea_dim - y0;
			const int n  = 2 * std::max(std::abs(dx), std::abs(dy));
			for (int i = 1; i <= n; ++i) {
				const int x = x0 + (2 * dx * i + (dx < 0 ? -n : n)) / (2 * n);
				const int y = y0 + (2 * dy * i + (dy < 0 ? -n : n)) / (2 * n);
				if (okay(x, y) != 1) {
					return false;
				}
			}
			return true;
		};
		std::vector<std::pair<int, int>> way;
		for (size_t i = 0; i + 1 < cells.size();) {
			size_t j = i + 1;
			for (size_t k = std::min(cells.size() - 1, i + 60); k > j; --k) {
				if (clear(cells[i], cells[k])) {
					j = k;
					break;
				}
			}
			way.emplace_back(
					cells[j] % sea_dim * sea_cell + sea_cell / 2, cells[j] / sea_dim * sea_cell + sea_cell / 2);
			i = j;
		}
		const Tile_coord end = way.empty() ? from : Tile_coord(way.back().first, way.back().second, 0);
		off                  = end.distance_2d(to);
		return way;
	}

	// Where to lie alongside to go ashore near a spot: the hull afloat, walkable
	// ground where the gangplank comes down, and a straight run in along her keel
	// (she turns the way she moves, and the gangplanks are in her sides).
	struct Berth {
		Tile_coord from;      // Start of the run in (the ship's center).
		Tile_coord at;        // The ship's center, alongside.
		Tile_coord ashore;    // Dry land there.
	};

	bool find_berth(Barge_object* ship, const Tile_coord& goal, Berth& best) {
		constexpr int     R    = 96;
		constexpr int     dim  = 2 * R + 1;
		Game_map*         gmap = Game_window::get_instance()->get_map();
		const TileRect    hull = ship->get_tile_footprint();
		std::vector<char> afloat(dim * dim, 0);
		std::vector<char> dry(dim * dim, 0);
		const int         x0 = goal.tx - R;
		const int         y0 = goal.ty - R;
		for (int y = 0; y < dim; ++y) {
			for (int x = 0; x < dim; ++x) {
				const int tx = x0 + x;
				const int ty = y0 + y;
				if (tx < 0 || ty < 0 || tx >= c_num_tiles || ty >= c_num_tiles) {
					continue;
				}
				const int cx = tx / c_tiles_per_chunk;
				const int cy = ty / c_tiles_per_chunk;
				gmap->ensure_chunk_read(cx, cy);
				const bool water = Game_map::get_terrain(gmap->get_terrain_num(cx, cy))
										   ->get_flat(tx % c_tiles_per_chunk, ty % c_tiles_per_chunk)
										   .get_info()
										   .is_water();
				int nl         = 0;
				afloat[y * dim + x] = water
									  && (hull.has_point(tx, ty)
										  || !Map_chunk::is_blocked(4, 0, tx, ty, 1, 1, nl, MOVE_SWIM, 0, 0));
				dry[y * dim + x] = !hull.has_point(tx, ty) && !Map_chunk::is_blocked(3, 1, tx, ty, 1, 1, nl, MOVE_WALK, 1);
			}
		}
		// Sums, to test a whole hull at once.
		std::vector<int> sum((dim + 1) * (dim + 1), 0);
		for (int y = 0; y < dim; ++y) {
			for (int x = 0; x < dim; ++x) {
				sum[(y + 1) * (dim + 1) + x + 1] = afloat[y * dim + x] + sum[y * (dim + 1) + x + 1]
												   + sum[(y + 1) * (dim + 1) + x] - sum[y * (dim + 1) + x];
			}
		}
		const auto floats = [&](int cx, int cy, int w, int h) {    // Center, as local tile.
			const int x = cx + w / 2 - w + 1;
			const int y = cy + h / 2 - h + 1;
			if (x < 0 || y < 0 || x + w > dim || y + h > dim) {
				return false;
			}
			const int s = dim + 1;
			return sum[(y + h) * s + x + w] - sum[y * s + x + w] - sum[(y + h) * s + x] + sum[y * s + x] == w * h;
		};
		const auto land = [&](int x, int y) {
			return x >= 0 && y >= 0 && x < dim && y < dim && dry[y * dim + x];
		};
		// The open water we can get to.
		std::vector<char> reach(sea_dim * sea_dim, 0);
		{
			std::vector<int> todo;
			const int        sx = ship->get_center().tx / sea_cell;
			const int        sy = ship->get_center().ty / sea_cell;
			for (int y = -4; y <= 4; ++y) {
				for (int x = -4; x <= 4; ++x) {
					if (sea_room(sx + x, sy + y)) {
						reach[(sy + y) * sea_dim + sx + x] = 1;
						todo.push_back((sy + y) * sea_dim + sx + x);
					}
				}
			}
			while (!todo.empty()) {
				const int c = todo.back();
				todo.pop_back();
				static const int d4[4][2] = {
						{ 1,  0},
                        {-1,  0},
                        { 0,  1},
                        { 0, -1}
                };
				for (const auto& d : d4) {
					const int x = c % sea_dim + d[0];
					const int y = c / sea_dim + d[1];
					if (sea_room(x, y) && !reach[y * sea_dim + x]) {
						reach[y * sea_dim + x] = 1;
						todo.push_back(y * sea_dim + x);
					}
				}
			}
		}
		const int beam   = std::min(ship->get_xtiles(), ship->get_ytiles());
		const int length = std::max(ship->get_xtiles(), ship->get_ytiles());
		long      best_d = -1;
		for (int cy = 0; cy < dim; ++cy) {
			for (int cx = 0; cx < dim; ++cx) {
				const long d = static_cast<long>(cx - R) * (cx - R) + static_cast<long>(cy - R) * (cy - R);
				if (best_d >= 0 && d >= best_d) {
					continue;
				}
				for (int turn = 0; turn < 2; ++turn) {    // 0: north-south, 1: east-west.
					const int w = turn ? length : beam;
					const int h = turn ? beam : length;
					if (!floats(cx, cy, w, h)) {
						continue;
					}
					for (int side = -1; side <= 1; side += 2) {
						// From the hull's edge outwards.
						const int edge = side > 0 ? beam / 2 : beam / 2 - beam + 1;
						bool      ok   = true;
						for (int out = 3; out <= 7 && ok; ++out) {
							const int half = out <= 5 ? 3 : 0;
							for (int k = -half; k <= half && ok; ++k) {
								const int o = edge + side * out;
								ok          = turn ? land(cx + k, cy + o) : land(cx + o, cy + k);
							}
						}
						for (int way = -1; way <= 1 && ok; way += 2) {
							for (int run = 40; run >= 16 && ok; run -= 8) {
								for (int slant = run / 2; slant >= 0; slant -= run / 4) {
									const int along = -way * run;
									const int off   = -side * slant;
									const int fx    = cx + (turn ? along : off);
									const int fy    = cy + (turn ? off : along);
									if (fx + x0 < 0 || fy + y0 < 0 || fx + x0 >= c_num_tiles || fy + y0 >= c_num_tiles
										|| !reach[(fy + y0) / sea_cell * sea_dim + (fx + x0) / sea_cell]) {
										continue;
									}
									bool clear = true;
									for (int i = 1; i <= run && clear; ++i) {
										clear = floats(fx + (cx - fx) * i / run, fy + (cy - fy) * i / run, w, h);
									}
									if (!clear) {
										continue;
									}
									best_d      = d;
									best.from   = Tile_coord(fx + x0, fy + y0, 0);
									best.at     = Tile_coord(cx + x0, cy + y0, 0);
									const int o = edge + side * 5;
									best.ashore = Tile_coord(cx + x0 + (turn ? 0 : o), cy + y0 + (turn ? o : 0), 0);
									ok          = false;    // Good enough: look for a nearer one.
									break;
								}
							}
						}
					}
				}
			}
		}
		return best_d >= 0;
	}

	// The ship we stand on, under sail or not.
	Barge_object* ship_aboard(Game_window* gwin) {
		Actor* const       av = gwin->get_main_actor();
		const Tile_coord   at = av->get_tile();
		Game_object_vector found;
		constexpr int      barge_shape = 961;
		Game_object::find_nearby(found, at, barge_shape, 32, 0x10);
		for (Game_object* obj : found) {
			Barge_object* b = obj ? obj->as_barge() : nullptr;
			if (b && b->get_tile_footprint().has_world_point(at.tx, at.ty)) {
				return b;
			}
		}
		return nullptr;
	}

	// One of her fittings, from anywhere on board: the sails, or the gangplank
	// on the side where there is something to walk onto.
	Game_object* ship_part(Game_window* gwin, string want) {
		Barge_object* ship = ship_aboard(gwin);
		want.erase(std::remove(want.begin(), want.end(), ' '), want.end());
		if (!ship || want.empty()) {
			return nullptr;
		}
		const bool     plank = want.find("plank") != string::npos;
		const TileRect hull  = ship->get_tile_footprint();
		const bool     ns    = hull.w < hull.h;    // Lying north-south.
		TileRect       area  = hull;
		if (plank) {    // It may be down already.
			area.x -= ns ? 4 : 0;
			area.w += ns ? 8 : 0;
			area.y -= ns ? 0 : 4;
			area.h += ns ? 0 : 8;
		}
		const Tile_coord   mid(hull.x + hull.w / 2, hull.y + hull.h / 2, 0);
		Game_object_vector objs;
		Game_object::find_nearby(objs, mid, -1, 24, 128);
		Game_object* best   = nullptr;
		int          best_s = -1;
		for (Game_object* obj : objs) {
			if (!obj || obj->as_actor()) {
				continue;
			}
			string nm = obj->get_name();
			nm.erase(std::remove(nm.begin(), nm.end(), ' '), nm.end());
			std::transform(nm.begin(), nm.end(), nm.begin(), ::tolower);
			const Tile_coord t = obj->get_tile();
			if (nm.empty() || nm.find(want) == string::npos || !area.has_point(t.tx, t.ty)) {
				continue;
			}
			int score = 0;
			if (plank) {
				const int side = (ns ? t.tx - mid.tx : t.ty - mid.ty) < 0 ? -1 : 1;
				for (int out = 1; out <= 6; ++out) {
					const int edge = side < 0 ? (ns ? hull.x : hull.y) : (ns ? hull.x + hull.w : hull.y + hull.h) - 1;
					int       nl   = 0;
					const int x    = ns ? edge + side * out : t.tx;
					const int y    = ns ? t.ty : edge + side * out;
					score += !Map_chunk::is_blocked(3, 1, x, y, 1, 1, nl, MOVE_WALK, 1);
				}
			}
			if (score > best_s) {
				best_s = score;
				best   = obj;
			}
		}
		return best;
	}

	// The ship we are sailing, if any.
	Barge_object* our_ship(Game_window* gwin) {
		Barge_object* b = gwin->get_moving_barge();
		return b && b->contains(gwin->get_main_actor()) ? b : nullptr;
	}

	const char* attack_mode_name(int mode) {
		static const char* const names[] = {"nearest", "weakest", "strongest", "berserk", "protect",
											"defend",  "flank",   "flee",      "random",  "manual"};
		return mode >= 0 && mode < 10 ? names[mode] : "";
	}

	bool with_us(Actor* av, Actor* who) {
		return who->get_tile().distance_2d(av->get_tile()) <= 16;
	}

	// Into whose pack: "to" a companion in reach, or the Avatar's own. A player
	// drags a thing onto anyone's picture. Null, with a reason, when it cannot be.
	Actor* pack_for(Game_window* gwin, Actor* av, const std::string& action_json, std::string& why) {
		std::string to;
		if (!get_string(action_json, "to", to) || to.empty() || lower(to) == "me" || lower(to) == "avatar") {
			return av;
		}
		Actor* const who = companion(gwin, lower(to));
		if (!who) {
			why = "no companion called '" + to + "'";
		} else if (!with_us(av, who)) {
			why = person_name(who) + " is too far away";
			return nullptr;
		}
		return who;
	}

	// "you are not carrying a hammer", and who is.
	std::string not_carrying(Game_window* gwin, const std::string& wanted) {
		std::string msg = "you are not carrying '" + wanted + "'";
		Actor*      list[16];
		const int   cnt = gwin->get_party(list, 0);
		for (int i = 0; i < cnt; i++) {
			if (list[i] && carried_item(list[i], wanted)) {
				msg += " - " + person_name(list[i]) + " has one (add \\\"from\\\":\\\"" + person_name(list[i]) + "\\\")";
				break;
			}
		}
		return "{\"ok\":false,\"error\":\"" + msg + "\"}";
	}

	// Close any open container/body windows before walking: Exult blocks
	// movement while one is up, and goto/move used to report "ok" and do
	// nothing. A player just closes them and walks on.
	bool close_windows(Game_window* gwin) {
		Gump_manager* gm = gwin->get_gump_man();
		if (gm && gm->showing_gumps(true)) {
			gm->close_all_gumps();
			return true;
		}
		return false;
	}
	string talk_check(const string& name);    // fwd decl (defined below)
	string buildings(int radius);             // fwd decl (defined below)

	string observe() {
		std::ostringstream os;
		os << '{';

		Game_window* gwin = Game_window::get_instance();
		if (!gwin) {
			os << json_bool("world_loaded", false) << '}';
			return os.str();
		}

		Actor* av = gwin->get_main_actor();
		os << json_bool("world_loaded", av != nullptr);

		if (av) {
			const Tile_coord t = av->get_tile();
			os << ',' << "\"player\":{";
			os << json_str("name", av->get_name());
			os << ',' << json_int("tx", t.tx);
			os << ',' << json_int("ty", t.ty);
			os << ',' << json_int("tz", t.tz);
			os << ',' << json_int("hp", av->get_property(Actor::health));
			// Max HP == strength in U7 (health is capped at strength). Emit it
			// so the agent knows current-vs-max and doesn't think full HP is low.
			os << ',' << json_int("max_hp", av->get_property(Actor::strength));
			os << ',' << json_int("str", av->get_property(Actor::strength));
			os << ',' << json_int("dex", av->get_property(Actor::dexterity));
			os << ',' << json_int("int", av->get_property(Actor::intelligence));
			os << ',' << json_int("mana", av->get_property(Actor::mana));
			os << ',' << json_int("food", av->get_property(Actor::food_level));
			if (Spellbook_object* book = GAME_BG ? carried_spellbook(av) : nullptr) {
				// The open spellbook, as a player leafs through it.
				os << ",\"spells\":[";
				bool first_spell = true;
				for (int sp = 0; sp < 72; sp++) {
					if (!book->has_spell(sp)) {
						continue;
					}
					os << (first_spell ? "{" : ",{") << json_str("name", spell_names[sp].name) << ','
					   << json_int("mana", sp / 8) << ',' << json_bool("aimed", spell_names[sp].aimed) << ','
					   << json_str("reagents", reagents_of(book, sp)) << ',' << json_int("enough_for", reagents_for(av, book, sp)) << ','
					   << json_str("cannot", why_not_cast(av, book, sp)) << '}';
					first_spell = false;
				}
				os << ']';
			}
			os << ",\"fights_with\":" << weapon_of(av);
			os << ",\"weapons\":" << weapons_carried(av);
			// The stats page a player opens before paying a trainer.
			os << ",\"stats\":{"
			   << json_int("strength", av->get_property(Actor::strength)) << ','
			   << json_int("dexterity", av->get_property(Actor::dexterity)) << ','
			   << json_int("intelligence", av->get_property(Actor::intelligence)) << ','
			   << json_int("combat", av->get_property(Actor::combat)) << ','
			   << json_int("magic", av->get_property(Actor::magic)) << ','
			   << json_int("mana", av->get_property(Actor::mana)) << ','
			   << json_int("experience", av->get_property(Actor::exp)) << ','
			   << json_int("level", av->get_level()) << ','
			   << json_int("training_points", av->get_property(Actor::training)) << '}';
			// Party gold (shape 644). The agent needs to know what it can AFFORD.
			// Shops take it from any companion's purse, so count them all:
			// "gold 0" while Sentri carried 80 kept a starving party hungry.
			int gold = av->count_objects(644, c_any_qual, c_any_framenum);
			{
				Actor*    list[16];
				const int cnt = gwin->get_party(list, 0);
				for (int i = 0; i < cnt; i++) {
					gold += list[i] ? list[i]->count_objects(644, c_any_qual, c_any_framenum) : 0;
				}
			}
			os << ',' << json_int("gold", gold);
			os << ',' << json_bool("dead", av->is_dead());
			// What ails the Avatar (the player sees a green glow when
			// poisoned; the agent saw only its health dropping).
			os << ",\"conditions\":[";
			{
				static const struct { int flag; const char* name; } _conds[] = {
					{Obj_flags::poisoned, "poisoned"}, {Obj_flags::asleep, "asleep"},
					{Obj_flags::paralyzed, "paralyzed"}, {Obj_flags::cursed, "cursed"},
					{Obj_flags::charmed, "charmed"}, {Obj_flags::invisible, "invisible"},
					{Obj_flags::protection, "protected"}};
				bool cf = true;
				for (const auto& c : _conds) {
					if (av->get_flag(c.flag)) {
						os << (cf ? "" : ",") << '"' << c.name << '"';
						cf = false;
					}
				}
			}
			os << ']';
			// ALWAYS-ON inventory: what the Avatar is wearing (per slot) and
			// carrying. A human always sees their pack; without this the agent
			// acts blind to its own items (doesn't know it holds a key, the
			// deed, the pitchfork, etc.). Compact so it fits every turn.
			{
				static const struct { int slot; const char* name; } _slots[] = {
					{head, "head"}, {torso, "torso"}, {legs, "legs"},
					{feet, "feet"}, {lhand, "weapon"}, {rhand, "otherhand"},
					{belt, "belt"}, {amulet, "amulet"}, {cloak, "cloak"},
					{gloves, "gloves"}, {lfinger, "ring"}, {quiver, "quiver"},
					{back_2h, "back"}, {back_shield, "back"}, {earrings, "earrings"}};
				os << ',' << "\"worn\":{";
				bool wf = true;
				for (const auto& s : _slots) {
					Game_object* it = av->get_readied(s.slot);
					if (it && !it->get_name().empty()) {
						if (!wf) { os << ','; }
						wf = false;
						os << '"' << s.name << "\":\"" << json_escape(it->get_name()) << '"';
					}
				}
				os << "},\"carrying\":[";
				bool cf = true;
				int cc = 0;
				Container_game_object* pk = av->get_readied(backpack)
						? av->get_readied(backpack)->as_container() : nullptr;
				std::vector<Container_game_object*> st;
				if (pk) { st.push_back(pk); }
				while (!st.empty() && cc < 300) {
					Container_game_object* c = st.back();
					st.pop_back();
					Object_iterator it(c->get_objects());
					Game_object* inner;
					while ((inner = it.get_next()) != nullptr && cc < 300) {
						if (!inner->get_name().empty()) {
							if (!cf) { os << ','; }
							cf = false;
							os << '"' << json_escape(inner->get_name()) << '"';
							++cc;
						}
						if (Container_game_object* ic = inner->as_container()) {
							st.push_back(ic);
						}
					}
				}
				os << ']';
			}
			os << '}';
		}

		// Time of day - so the agent knows when NPCs sleep/are available and can
		// choose to wait for morning.
		if (Game_clock* clk = gwin->get_clock()) {
			const int hr = clk->get_hour();
			os << ',' << json_int("hour", hr);
			os << ',' << json_int("minute", clk->get_minute());
			os << ',' << json_int("day", clk->get_day());
			const char* part = (hr < 6) ? "night" : (hr < 12) ? "morning"
					: (hr < 18) ? "afternoon" : (hr < 21) ? "evening" : "night";
			os << ',' << json_str("time_of_day", part);
			// Most townsfolk sleep roughly 21:00-06:00.
			os << ',' << json_bool("is_night", hr >= 21 || hr < 6);
		}

		os << ',' << json_bool("in_combat", gwin->in_combat());
		os << ',' << json_bool("moving", gwin->is_moving());
		if (Barge_object* ship = our_ship(gwin)) {
			os << ",\"ship\":{" << json_int("tx", ship->get_center().tx) << ',' << json_int("ty", ship->get_center().ty) << ','
			   << json_int("wide", ship->get_xtiles()) << ',' << json_int("long", ship->get_ytiles()) << ','
			   << json_bool("moving", ship->is_moving()) << '}';
		}
		os << ',' << json_bool("held", g_held) << ',' << json_str("held_why", g_hold_why);
		os << ',' << json_bool("in_dungeon", gwin->is_in_dungeon() != 0);
		// Under a roof: the same test Exult uses to hide roofs when you walk
		// into a building. Lets the agent tell inside a building from just
		// outside its door.
		os << ',' << json_bool("indoors", gwin->is_main_actor_inside());
		// The Avatar's own standing order for a fight: left on "flee" after a
		// fight from afar, every later attack ran from its target, and
		// nothing on view said why.
		if (av) {
			os << ',' << json_str("fights", attack_mode_name(av->get_attack_mode()));
		}
		// The party, wherever they are: companions drop out of "nearby" when
		// they lag behind or get stuck, and the agent then thinks it is alone.
		os << ",\"party_members\":[";
		if (av) {
			Actor*          party[9];
			const int       cnt = gwin->get_party(party, 0);
			const Tile_coord at = av->get_tile();
			for (int i = 0; i < cnt; ++i) {
				Actor* m = party[i];
				if (!m) {
					continue;
				}
				// Stragglers: Exult brings a far-off companion up to the leader
				// (approach from off-screen, else appear beside him) only when
				// the leader is NOT walking a computed path - and the agent's
				// Avatar always is. So companions that fell behind at a door
				// stayed behind for good. Once the Avatar has stopped, give
				// them the same catch-up.
				// Someone told to flee runs on after the weapons are put away, and
				// stands still for good once out of sight: call him back.
				if (!gwin->in_combat() && m != av && !m->is_dead() && !m->get_flag(Obj_flags::asleep)
					&& m->can_act_charmed() && m->get_schedule_type() == Schedule::combat) {
					m->set_schedule_type(Schedule::follow_avatar);
				}
				if (!av->is_moving() && !m->is_dead()
					&& m->get_schedule_type() == Schedule::follow_avatar
					&& !m->get_flag(Obj_flags::asleep) && m->distance(av) > 20) {
					m->follow(av);
				}
				const Tile_coord mt = m->get_tile();
				os << (i ? "," : "") << '{' << json_str("name", person_name(m)) << ','
				   << json_int("dx", mt.tx - at.tx) << ',' << json_int("dy", mt.ty - at.ty)
				   << ',' << json_int("hp", m->get_property(Actor::health)) << ','
				   << json_int("max_hp", m->get_property(Actor::strength)) << ','
				   << json_int("food", m->get_property(Actor::food_level)) << ','
				   << json_bool("poisoned", m->get_flag(Obj_flags::poisoned)) << ','
				   << json_bool("asleep", m->get_flag(Obj_flags::asleep)) << ','
				   << json_str("mode", m->get_schedule_type() == Schedule::follow_avatar
											   ? "following you"
											   : m->get_schedule_type() == Schedule::wait
													 ? "told to WAIT"
													 : m->get_schedule_type() == Schedule::combat
														   ? "fighting"
														   : "doing something else")
				   << ',' << json_int("schedule", m->get_schedule_type()) << ','
				   << json_str("fights", attack_mode_name(m->get_attack_mode())) << ',' << json_bool("protected", m->is_combat_protected()) << ",\"fights_with\":" << weapon_of(m)
				   << ",\"weapons\":" << weapons_carried(m)
				   << ','
				   << json_bool("dead", m->is_dead()) << '}';
			}
		}
		os << ']';
		// Everyone's page, for the web inspector: the agent asks with 'inventory'.
		{
			Actor*    all[16];
			const int n = gwin->get_party(all, 1);
			os << ",\"sheets\":[";
			for (int i = 0, k = 0; i < n; ++i) {
				if (all[i]) {
					os << (k++ ? "," : "") << sheet_of(all[i]);
				}
			}
			os << ']';
		}
		os << ',' << json_bool("map_open", g_llm_map_open);
		os << ',' << json_bool("viewing", g_llm_view_until != 0);
		if (g_llm_late_count > 0) {
			os << ",\"late_read\":{" << json_int("count", g_llm_late_count) << ',' << json_str("target", g_llm_late_target)
			   << ',' << json_str("text", g_llm_late_text) << '}';
		}
		if (g_llm_map_open && !g_llm_map_shot.empty()) {
			os << ',' << json_str("map_image", g_llm_map_shot);
		}
		// A container/body gump (or menu) is open, which blocks movement until
		// you take what you want and "close" it.
		{
			Gump_manager* gm = gwin->get_gump_man();
			const bool open = gm && gm->showing_gumps(true);
			os << ',' << json_bool("gump_open", open);
			// Report the contents of the container whose gump is ACTUALLY open,
			// so the driver loots the right thing (not some other nearby bag).
			// Scan nearby objects; the one with an open gump is the open one.
			os << ',' << "\"gump_contents\":[";
			if (open && av) {
				const Tile_coord at = av->get_tile();
				Game_object_vector cobjs;
				Game_object::find_nearby(cobjs, at, -1, 6, 128);
				Container_game_object* opencont = nullptr;
				for (Game_object* obj : cobjs) {
					if (!obj) {
						continue;
					}
					Container_game_object* cc = obj->as_container();
					if (cc && gm->find_gump(obj)) {
						opencont = cc;
						break;
					}
				}
				if (opencont) {
					bool cfirst = true;
					Object_iterator it(opencont->get_objects());
					Game_object* inner;
					int ccount = 0;
					while ((inner = it.get_next()) != nullptr && ccount < 30) {
						const std::string inm = inner->get_name();
						if (inm.empty()) {
							continue;
						}
						if (!cfirst) {
							os << ',';
						}
						cfirst = false;
						os << '"' << json_escape(inm) << '"';
						++ccount;
					}
				}
			}
			os << ']';
		}

		// Nearby NPCs.
		os << ',' << "\"nearby\":[";
		{
			const Tile_coord at = av ? av->get_tile() : Tile_coord(0, 0, 0);
			// Use a STABLE radius-based actor scan rather than the volatile
			// proximity manager (get_nearby_npcs flickered turn-to-turn and
			// reported NPCs from far off inconsistently). This gives the agent a
			// consistent, screen-like view of who is nearby - what a human sees.
			Actor_vector actors;
			if (av) {
				Game_object::find_nearby_actors(actors, at, c_any_shapenum, 24);
			}
			std::vector<std::pair<int, Actor*>> sorted;
			for (Actor* npc : actors) {
				if (!npc || npc == av || npc_out_of_sight(npc)) {
					continue;
				}
				const Tile_coord nt = npc->get_tile();
				sorted.emplace_back(std::abs(nt.tx - at.tx) + std::abs(nt.ty - at.ty), npc);
			}
			std::sort(sorted.begin(), sorted.end(),
					  [](const auto& a, const auto& b) { return a.first < b.first; });
			bool first = true;
			int  count = 0;
			// Where one can walk from here, worked out when the first foe is told
			// of: one behind rock is no threat, however near it looks.
			// Each by its own way of moving: a drake flies where we cannot walk.
			std::map<int, std::set<std::pair<int, int>>> ways;
			const auto                                   way_to = [&](Actor* who) {
                constexpr int reach = 30;
                const int     flags = who->get_type_flags();
                auto&         walkable = ways[flags];
                if (walkable.empty()) {
                    std::deque<Tile_coord> queue{at};
                    walkable.emplace(0, 0);
                    while (!queue.empty()) {
                        const Tile_coord f = queue.front();
                        queue.pop_front();
                        for (int dir = 0; dir < 8; ++dir) {
                            Tile_coord to((f.tx + step_x[dir] + c_num_tiles) % c_num_tiles,
                                          (f.ty + step_y[dir] + c_num_tiles) % c_num_tiles, f.tz);
                            const int  gx = Tile_coord::delta(at.tx, to.tx);
                            const int  gy = Tile_coord::delta(at.ty, to.ty);
                            if (std::abs(gx) > reach || std::abs(gy) > reach || walkable.count({gx, gy})) {
                                continue;
                            }
                            const Tile_coord flat = to;
                            if (!can_step(av, f, to, flags)) {
                                const Game_object* const in_way = Game_object::find_blocking(flat);
                                if (!in_way || !in_way->get_info().is_door()) {
                                    continue;
                                }
                                to = flat;    // It may open.
                            }
                            walkable.emplace(gx, gy);
                            queue.push_back(to);
                        }
                    }
                }
                const TileRect foot = who->get_footprint();
                for (int y = -1; y <= foot.h; ++y) {
                    for (int x = -1; x <= foot.w; ++x) {
                        if (walkable.count({Tile_coord::delta(at.tx, (foot.x + x + c_num_tiles) % c_num_tiles),
                                            Tile_coord::delta(at.ty, (foot.y + y + c_num_tiles) % c_num_tiles)})) {
                            return true;
                        }
                    }
                }
                return false;
			};
			for (auto& [d, npc] : sorted) {
				if (count++ >= 24) {    // cap payload size
					break;
				}
				const Tile_coord nt = npc->get_tile();
				if (!first) {
					os << ',';
				}
				first = false;
				os << '{';
				os << json_str("name", person_name(npc));
				os << ',' << json_int("num", npc->get_npc_num());
				// Monsters all have the same number: this tells them apart.
				os << ',' << json_int("id", static_cast<int>((reinterpret_cast<uintptr>(npc) >> 3) & 0x3fffffff));
				os << ',' << json_int("tx", nt.tx);
				os << ',' << json_int("ty", nt.ty);
				os << ',' << json_int("dx", nt.tx - at.tx);
				os << ',' << json_int("dy", nt.ty - at.ty);
				// Relative elevation: dz>0 = higher than you, dz<0 = lower.
				// same_level=false means this NPC is on a different floor/level
				// and is NOT directly reachable without changing elevation.
				os << ',' << json_int("dz", nt.tz - at.tz);
				os << ',' << json_bool("same_level", nt.tz == at.tz);
				os << ',' << json_bool("in_party", npc->get_party_id() >= 0);
				os << ',' << json_bool("dead", npc->is_dead());
				// HOSTILE: evil/chaotic alignment = a creature that is or will be
				// an enemy (monsters, brigands). Lets the agent decide to attack
				// or flee - a human recognizes a wolf/troll on sight. Party and
				// dead excluded.
				{
					const int al = npc->get_effective_alignment();
					const bool hostile = !npc->is_dead()
							&& npc->get_party_id() < 0
							&& (al == Actor::evil || al == Actor::chaotic);
					if (hostile) {
						os << ',' << json_bool("hostile", true);
					}
					if ((hostile || npc->get_schedule_type() == Schedule::combat) && npc->get_party_id() < 0 && !npc->is_dead()
						&& !way_to(npc)) {
						os << ',' << json_bool("no_way", true);
					}
					// Whom they are going for: seen on screen, they turn and
					// close in on someone.
					if (!npc->is_dead() && !npc->get_flag(Obj_flags::asleep)
						&& npc->get_schedule_type() == Schedule::combat) {
						Game_object* prey = npc->get_target();
						if (Actor* pa = prey ? prey->as_actor() : nullptr) {
							os << ',' << json_str("attacking", pa == av ? std::string("you") : person_name(pa));
						}
					}
				}
				// Status the agent should know before trying to interact - most
				// importantly SLEEPING (can't be talked to). Report the most
				// relevant single status word.
				{
					const char* st = nullptr;
					if (npc->get_flag(Obj_flags::asleep)
							|| npc->get_schedule_type() == Schedule::sleep) {
						st = "sleeping";
					} else if (npc->get_flag(Obj_flags::paralyzed)) {
						st = "paralyzed";
					} else if (npc->get_flag(Obj_flags::poisoned)) {
						st = "poisoned";
					} else if (npc->get_flag(Obj_flags::charmed)) {
						st = "charmed";
					} else if (npc->get_flag(Obj_flags::cursed)) {
						st = "cursed";
					} else if (npc->get_schedule_type() == Schedule::combat) {
						st = "hostile";
					}
					if (st) {
						os << ',' << json_str("condition", st);
					}
				}
				os << '}';
			}
		}
		os << ']';

		// What catches the eye anywhere on the screen, however far off and
		// however much else lies about: a moongate in its ring of stones.
		os << ",\"sights\":[";
		if (av) {
			const Tile_coord   at = av->get_tile();
			Game_object_vector all;
			// With the eggs (16): a moongate is kept as one, though it is seen.
			Game_object::find_nearby(all, at, -1, 22, 128 | 16);
			int shown = 0;
			for (Game_object* obj : all) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				const std::string nm  = obj->get_name();
				const std::string low = lower(nm);
				static const char* const striking[]
						= {"moongate", "black gate", "standing stone", "monolith", "altar",    "shrine",   "statue",   "meteor",
						   "generator", "campfire",  "tombstone",     "columns",  "pedestal", "guillotine", "stocks", "stone harpie",
						   "telescope", "sword in a stone", "orrery", "cave door", "knight's bridge piece"};
				const bool strikes = low == "ship" || low == "pillar"
									 || (low == "cavern" && !gwin->is_in_dungeon())
									 || std::any_of(std::begin(striking), std::end(striking), [&low](const char* w) {
											return low.find(w) != std::string::npos;
										});
				const Tile_coord ot = obj->get_tile();
				if (!strikes || std::abs(ot.ty - at.ty) > 15 || ot.tz - at.tz > 9 || at.tz - ot.tz > 9) {
					continue;
				}
				if (++shown > 60) {
					break;
				}
				os << (shown > 1 ? ",{" : "{") << json_str("name", nm) << ',' << json_int("shape", obj->get_shapenum()) << ','
				   << json_int("dx", ot.tx - at.tx) << ','
				   << json_int("dy", ot.ty - at.ty);
				// What lies on an altar is the point of it: bones, say.
				if (low.find("altar") != std::string::npos || low.find("pedestal") != std::string::npos) {
					const Shape_info&  info = obj->get_info();
					const int          wide = info.get_3d_xtiles(obj->get_framenum());
					const int          deep = info.get_3d_ytiles(obj->get_framenum());
					Game_object_vector close;
					Game_object::find_nearby(close, ot, -1, 6, 128);
					std::set<std::string> on;
					int                   blood = 0;
					for (Game_object* thing : close) {
						if (!thing || thing == obj || thing->as_actor()) {
							continue;
						}
						const Tile_coord  tt = thing->get_tile();
						const std::string tn = thing->get_name();
						if (lower(tn).find("blood") != std::string::npos) {
							++blood;
						} else if (!tn.empty() && tt.tz > ot.tz && tt.tz <= ot.tz + info.get_3d_height() + 1 && tt.tx <= ot.tx + 1
								   && tt.tx >= ot.tx - wide && tt.ty <= ot.ty + 1 && tt.ty >= ot.ty - deep) {
							on.insert(tn);
						}
					}
					std::string list;
					for (const std::string& tn : on) {
						list += (list.empty() ? "" : ", ") + tn;
					}
					if (!list.empty()) {
						os << ',' << json_str("on", list);
					}
					if (blood > 0) {
						os << ',' << json_int("blood", blood);
					}
				}
				os << '}';
			}
		}
		os << ']';
		// Nearby interactable objects (non-NPC items on screen), by name,
		// closest first so a busy scene (e.g. a murder scene) leads with its
		// most relevant items rather than random furniture.
		os << ',' << "\"objects\":[";
		if (av) {
			Game_object_vector objs;
			const Tile_coord   at = av->get_tile();
			Game_object::find_nearby(objs, at, -1, 12, 128);
			// Collect (rank, distance, obj). We rank likely-interactable items
			// (takeable loot, containers, bodies) ahead of bulk scenery
			// (walls, roofs, fences, trees) so a scene crowded with structure
			// doesn't push the actual items (e.g. jewelry on a table) past the
			// output cap and hide them from the agent.
			std::vector<std::tuple<int, int, Game_object*>> items;
			for (Game_object* obj : objs) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				if (obj->get_name().empty()) {
					continue;
				}
				const Shape_info& info = obj->get_info();
				const Tile_coord ot = obj->get_tile();
				// Z-LEVEL RULE (mirror the grid): only STRUCTURE (building-class
				// walls/roofs/floors) is restricted to the avatar's level so it
				// can't clutter navigation with other floors. Real OBJECTS
				// (items/containers/bodies) - and people, handled elsewhere -
				// stay visible across levels so you can still see a chest
				// upstairs or a body below. Goal: simpler navigation.
				if (info.get_shape_class() == Shape_info::building) {
					// Floor-based rule, matching Exult's own convention
					// (get_lift() / 5 == floor, used throughout schedule.cc):
					// a building-class structure belongs to the avatar's floor
					// only when its BASE lift is on the same 5-tz storey. This
					// fixes the "standing on top of a wall" case, where the
					// avatar's elevated tz (e.g. 5) previously fell inside a
					// tall GROUND wall's span [0..3+] and let lower/other-floor
					// structures bleed onto the current-floor outline.
					const int struct_floor = ot.tz / 5;
					const int avatar_floor = at.tz / 5;
					if (struct_floor != avatar_floor) {
						continue;    // structure on a different floor
					}
				}
				const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
				const auto sclass = info.get_shape_class();
				std::string low = obj->get_name();
				std::transform(low.begin(), low.end(), low.begin(), ::tolower);
				auto has = [&low](const char* w) {
					return low.find(w) != std::string::npos;
				};
				// Bulk scenery: repeated structure/ground clutter. Kept but
				// deduped by name (see emission) so it never floods the list.
				const bool bulk = has("roof") || has("wall") || has("fence")
						  || has("tree") || has("floor") || has("blood")
						  || has("garbage") || has("rubble") || has("grass")
						  || has("dirt") || has("water");
				const bool scenery = info.is_solid()
						  || sclass == Shape_info::building
						  || sclass == Shape_info::unusable;
				// Notable: things worth going to / picking up / investigating.
				const bool notable
						  = info.is_body_shape() || obj->as_container()
						  || has("body") || has("victim") || has("corpse")
						  || has("chest") || has("key") || has("scroll")
						  || has("book") || has("note") || has("letter")
						  || has("document") || has("parchment")
						  || has("gold") || has("gem") || has("ring")
						  || has("statue") || has("gargoyle") || has("jewel")
						  || has("potion") || has("wand") || has("sword")
						  || has("shield") || has("armor") || has("lever")
						  || has("switch") || has("altar") || has("shrine")
						  || has("pitchfork") || has("tongs") || has("moongate");
				// Rank 0 = notable, 1 = normal item, 2 = bulk scenery.
				// What can be picked up is no scenery, solid or not: a cut
				// pumpkin was hidden by the hundred growing round it.
				int rank = notable ? 0 : ((bulk || scenery) && !obj->is_dragable()) ? 2 : 1;
				items.emplace_back(rank, d, obj);
			}
			// Sort by rank first (interesting before scenery), then distance.
			std::sort(items.begin(), items.end(),
					  [](const auto& a, const auto& b) {
						  if (std::get<0>(a) != std::get<0>(b)) {
							  return std::get<0>(a) < std::get<0>(b);
						  }
						  return std::get<1>(a) < std::get<1>(b);
					  });
			bool first = true;
			int  count = 0;
			// Count bulk-scenery occurrences by name so we can collapse repeats
			// (e.g. 9x "blood", many "wood roof") into ONE entry with a count
			// instead of flooding the list and hiding real items.
			std::map<std::string, int> scenery_seen;
			std::map<std::string, int> loose_seen;
			for (auto& [rank, d, obj] : items) {
				if (count >= 24) {
					break;
				}
				const std::string nm = agent_obj_name(obj);
				if (rank == 2) {
					int& n = scenery_seen[nm];
					++n;
					if (n > 1) {
						continue;    // already emitted this scenery name once
					}
				} else if (rank == 1) {
					if (++loose_seen[nm] > 6) {
						continue;    // a whole heap: the nearest will do
					}
				}
				++count;
				const Tile_coord  ot   = obj->get_tile();
				const Shape_info& info = obj->get_info();
				const bool is_body = info.is_body_shape();
				// A body is only LOOTABLE if it is a container (e.g. the slain
				// gargoyle you can search). A body-shape that is NOT a container
				// (e.g. a ritually-murdered corpse) has nothing to take -
				// searching it is pointless. Distinguish them so the agent
				// doesn't loop searching a non-lootable corpse.
				const bool is_lootable_body = is_body && obj->as_container();
				if (!first) {
					os << ',';
				}
				first = false;
				os << '{';
				os << json_str("name", nm);
				os << ',' << json_int("dx", ot.tx - at.tx);
				os << ',' << json_int("dy", ot.ty - at.ty);
				os << ',' << json_int("dz", ot.tz - at.tz);
				if (ot.tz != at.tz) {
					os << ',' << json_bool("same_level", false);
				}
				if (is_lootable_body) {
					os << ',' << json_bool("body", true);    // searchable/lootable
				} else if (is_body) {
					// A corpse with nothing to loot - searching does nothing.
					os << ',' << json_bool("corpse", true);
				} else if (obj->as_container()) {
					// A non-body CONTAINER (chest, desk, drawer, bag, barrel,
					// crate, backpack, ...). It is searchable/openable/lootable -
					// flag it so the agent (and the driver's search guard) treat
					// it like a body for looting, not as inert scenery.
					os << ',' << json_bool("container", true);
				}
				// Town EXIT: a portcullis / town gate / gateway is how you leave
				// the town to the outside world. Flag it so the agent knows this
				// is the way out (a human recognises the big gate on sight).
				{
					std::string _lo = nm;
					std::transform(_lo.begin(), _lo.end(), _lo.begin(), ::tolower);
					if (_lo.find("portcullis") != std::string::npos
							|| _lo.find("gateway") != std::string::npos
							|| (_lo.find("gate") != std::string::npos
								&& _lo.find("gateway") == std::string::npos && _lo.find("moongate") == std::string::npos
								&& _lo.find("fence") == std::string::npos)) {
						os << ',' << json_bool("town_exit", true);
					}
				}
				// Ownership: an item flagged okay_to_take is free to take;
				// otherwise it may be someone's property (taking it is theft).
				// Report owned=true for not-okay-to-take, non-body items so the
				// agent can avoid stealing. Bodies/containers you loot are fine.
				if (!is_body && !obj->get_flag(Obj_flags::okay_to_take)
						&& !obj->as_container()) {
					os << ',' << json_bool("owned", true);
				}
				// If this is a container (body, bag, chest...), list what is
				// inside (recursively, so loot inside a bag inside a body shows).
				Container_game_object* cont = obj->as_container();
				if (cont) {
					os << ',' << "\"contents\":[";
					bool cfirst = true;
					int  ccount = 0;
					// Simple recursive walk (bounded) of the container tree.
					std::vector<Container_game_object*> stack{cont};
					while (!stack.empty() && ccount < 20) {
						Container_game_object* c = stack.back();
						stack.pop_back();
						Object_iterator it(c->get_objects());
						Game_object* inner;
						while ((inner = it.get_next()) != nullptr && ccount < 20) {
							const std::string inm = inner->get_name();
							if (!inm.empty()) {
								if (!cfirst) {
									os << ',';
								}
								cfirst = false;
								os << '"' << json_escape(inm) << '"';
								++ccount;
							}
							if (Container_game_object* ic = inner->as_container()) {
								stack.push_back(ic);
							}
						}
					}
					os << ']';
				}
				os << '}';
			}
		}
		os << ']';

		// What hurts whoever steps on it, by its name: [tx, ty] each.
		if (av) {
			const Tile_coord                                  at = av->get_tile();
			std::map<std::string, std::vector<std::pair<int, int>>> harm;
			for (int y = -20; y <= 20; ++y) {
				for (int x = -20; x <= 20; ++x) {
					const Tile_coord t((at.tx + x + c_num_tiles) % c_num_tiles, (at.ty + y + c_num_tiles) % c_num_tiles, at.tz);
					if (Egg_object* const f = harm_at(t)) {
						const std::string nm = f->get_name();
						harm[nm.empty() ? "a magic field" : f->is_dragable() ? nm + " (can be taken)" : nm].emplace_back(t.tx, t.ty);
					}
				}
			}
			os << ",\"hazards\":{";
			bool hfirst = true;
			for (const auto& [nm, tiles] : harm) {
				os << (hfirst ? "" : ",") << '"' << json_escape(nm) << "\":[";
				hfirst = false;
				for (size_t i = 0; i < tiles.size() && i < 60; ++i) {
					os << (i ? ",[" : "[") << tiles[i].first << ',' << tiles[i].second << ']';
				}
				os << ']';
			}
			os << '}';
		}

		// Every patch of blood in sight, and the footprints left in it. The
		// object list shows one "blood" however much there is, and the prints
		// not at all: they are frames of the blood shape that have no name.
		if (av) {
			const Tile_coord   at = av->get_tile();
			Game_object_vector around;
			Game_object::find_nearby(around, at, -1, 20, 128);
			constexpr int                 blood_shape = 912;    // BG
			std::set<std::pair<int, int>> spots;
			std::set<std::pair<int, int>> prints;
			for (Game_object* obj : around) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				const Tile_coord ot = obj->get_tile();
				if (ot.tz / 5 != at.tz / 5) {
					continue;
				}
				const std::string nm = obj->get_name();
				if (nm == "blood" && spots.size() < 120) {
					spots.emplace(ot.tx, ot.ty);
				} else if (GAME_BG && nm.empty() && obj->get_shapenum() == blood_shape
						   && prints.size() < 120) {
					prints.emplace(ot.tx, ot.ty);
				}
			}
			const auto list = [&os](const char* key, const std::set<std::pair<int, int>>& tiles) {
				os << ",\"" << key << "\":[";
				bool first = true;
				for (const auto& [bx, by] : tiles) {
					os << (first ? "[" : ",[") << bx << ',' << by << ']';
					first = false;
				}
				os << ']';
			};
			list("blood", spots);
			list("bloody_footprints", prints);
		}

		// Top-down ASCII map grid centered on the avatar. Match the HUMAN-
		// VISIBLE tile window so we show no more than a player sees: Exult
		// renders (get_width()/c_tilesize) x (get_height()/c_tilesize) tiles
		// (see gamerend.cc). The avatar is centered, so the half-extents are
		// half of each. Cap to keep the prompt bounded on huge windows.
		{
			int vis_w = 25, vis_h = 25;
			if (gwin && gwin->get_win()) {
				vis_w = gwin->get_width() / c_tilesize;
				vis_h = gwin->get_height() / c_tilesize;
			}
			// Half-extent so the full span (2*r+1) fits within the visible
			// tiles; cap the radii so the map stays a reasonable prompt size.
			int rx = (vis_w - 1) / 2;
			int ry = (vis_h - 1) / 2;
			if (rx > 20) rx = 20;
			if (ry > 14) ry = 14;
			if (rx < 4)  rx = 4;
			if (ry < 4)  ry = 4;
			std::string grid = build_grid(av, rx, ry);
			os << ',' << json_int("grid_radius_x", rx);
			os << ',' << json_int("grid_radius_y", ry);
			// Top-left tile of the grid, so grid cell [row][col] maps to the
			// absolute tile (origin_tx+col, origin_ty+row). Avatar is at center.
			os << ',' << json_int("grid_origin_tx", av->get_tile().tx - rx);
			os << ',' << json_int("grid_origin_ty", av->get_tile().ty - ry);
			os << ',' << json_str("grid_legend",
					"@=you C=companion &=person b=lootable-body x=corpse(empty) "
					"n=container *=item E=exit/route(gate/stairs) ~=water "
					"==fence/barrier +=closed_door /=open_door W=building-wall/roof "
					".=walkable #=blocked v=drop-off(open ground below-you're on an edge); "
					"north=up east=right. Cell [row][col] is tile "
					"(grid_origin_tx+col, grid_origin_ty+row). Walls/roofs (W) "
					"show only for YOUR floor; items and people show on any level "
					"(use stairs/ladders E to reach a different level).");
			os << ',' << json_str("grid", grid);
			// Streets: a person sees cobbled roads and follows them; the
			// walkability grid can't tell a street from a lawn. Same window
			// as the grid: '=' = paved (cobblestone/sidewalk/rut), '.' = not.
			{
				std::string     road;
				std::string     ground;
				std::map<std::string, int> terrain;
				Game_map*       gmap = gwin->get_map();
				const Tile_coord a   = av->get_tile();
				for (int dy = -ry; dy <= ry; ++dy) {
					for (int dx = -rx; dx <= rx; ++dx) {
						const int tx = (a.tx + dx + c_num_tiles) % c_num_tiles;
						const int ty = (a.ty + dy + c_num_tiles) % c_num_tiles;
						char      c  = '.';
						Map_chunk* ch = gmap ? gmap->get_chunk(tx / c_tiles_per_chunk,
															   ty / c_tiles_per_chunk)
											 : nullptr;
						if (ch) {
							const ShapeID fl = ch->get_flat(tx % c_tiles_per_chunk,
															ty % c_tiles_per_chunk);
							const int     sn = fl.get_shapenum();
							const char*   nm = sn >= 0 ? get_item_name(sn) : nullptr;
							if (nm) {
								const std::string s(nm);
								terrain[s]++;
								if (dx == 0 && dy == 0) {
									ground = s;
								}
								if (s == "cobblestone" || s == "sidewalk" || s == "rut") {
									c = '=';
								} else if (s == "dirt" || s.find("road") != std::string::npos
										   || s.find("path") != std::string::npos
										   || s.find("trail") != std::string::npos) {
									c = '-';    // unpaved road
								} else if (s.find("swamp") != std::string::npos
										   || fl.get_info().is_poisonous()) {
									c = '%';    // swamp: poisons whoever wades in
								}
							}
						}
						road.push_back(c);
					}
					if (dy < ry) {
						road.push_back('\n');
					}
				}
				os << ',' << json_str("road_grid", road);
				os << ',' << json_str("ground", ground);
				os << ",\"terrain_seen\":{";
				bool tf = true;
				for (const auto& [tn, cnt] : terrain) {
					os << (tf ? "" : ",") << '"' << json_escape(tn) << "\":" << cnt;
					tf = false;
				}
				os << '}';
			}
		}

		// Nearby doors (with open/closed state) so the agent can plan routes
		// and know when to "open" a door to pass through.
		os << ',' << "\"doors\":[";
		if (av) {
			Game_object_vector objs;
			const Tile_coord   at = av->get_tile();
			Game_object::find_nearby(objs, at, -1, 12, 128);
			bool first = true;
			int  count = 0;
			for (Game_object* obj : objs) {
				if (!obj || !obj->get_info().is_door()) {
					continue;
				}
				if (count++ >= 12) {
					break;
				}
				const Tile_coord ot     = obj->get_tile();
				// Closed iff the door's tile blocks a walker (the frame-number
				// guess was wrong for some door shapes: reported closed after
				// the avatar had opened it and walked through).
				// Exult's own test (the one its pathfinder uses to decide a
				// door needs opening). The "door tile blocks a walker" test
				// said closed for an OPEN door too - the open leaf still
				// stands on that tile.
				const bool closed = door_is_closed(obj);
				if (!first) {
					os << ',';
				}
				first = false;
				os << '{';
				os << json_str("name", obj->get_name());
				os << ',' << json_int("dx", ot.tx - at.tx);
				os << ',' << json_int("dy", ot.ty - at.ty);
				// Not for the agent's eyes: whether a lockpick did its work.
				os << ',' << json_bool("lock_holds", obj->get_framenum() % 4 >= 2);
				os << ',' << json_bool("closed", closed);
				// A door's picture shows its lock: a plate, or a green sign
				// that glows on one held by magic.
				if (closed && obj->get_framenum() % 4 >= 2) {
					os << ',' << json_str("lock", obj->get_framenum() % 4 == 3 ? "magic" : "locked");
				}
				os << '}';
			}
		}
		os << ']';

		// Active conversation.
		Usecode_machine* uc   = gwin->get_usecode();
		Conversation*    conv = uc ? uc->get_conversation() : nullptr;
		// A conversation is "in progress" (game paused; only conversation
		// actions work) whenever faces are on screen OR the NPC has speech
		// PENDING. This MUST match act()'s block condition, otherwise the model
		// is told it's free while every move is rejected as "in conversation"
		// (the deadlock: 30+ blocked gotos with no way to know it must continue).
		const bool       in_progress = conv
				&& (conv->get_num_faces_on_screen() > 0 || conv->is_npc_text_pending());
		const bool       convo_active
				= conv && conv->are_choices_active() && conv->get_num_answers() > 0;
		os << ',' << json_bool("conversation_in_progress", in_progress);
		os << ',' << json_bool("conversation_active", convo_active);
		os << ',' << "\"answers\":[";
		if (convo_active) {
			const int n = conv->get_num_answers();
			for (int i = 0; i < n; ++i) {
				if (i) {
					os << ',';
				}
				const char* a = conv->get_answer(i);
				os << '"' << json_escape(a ? a : "") << '"';
			}
		}
		os << ']';
		// The most recent line the NPC spoke, if any.
		os << ',' << json_str("npc_text", conv ? conv->get_last_npc_text() : std::string());
		// ...and who it was: people walk up and start talking by themselves,
		// and companions speak up in the middle of someone else's talk.
		if (in_progress && conv->get_last_speaker() > 0) {
			Actor* who = gwin->get_npc(conv->get_last_speaker());
			if (who) {
				os << ',' << json_str("speaker", who->get_name());
			}
		}

		// Ambient speech: floating text shown over characters/objects outside a
		// formal conversation (e.g. a cat's "Meeow", townsfolk barks, warnings).
		os << ',' << "\"ambient_speech\":[";
		{
			Effects_manager* eff = gwin->get_effects();
			bool             afirst = true;
			if (eff) {
				for (auto& [txt, speaker] : eff->get_active_texts()) {
					if (txt.empty()) {
						continue;
					}
					// Only report text that a CHARACTER is saying (a bark).
					// Exult also shows floating text for other reasons - most
					// notably an item's NAME when you single-click it. Those
					// have a non-actor item as their owner (or the text equals
					// the item's own name), and are NOT speech. Skip them so
					// clicking an item (e.g. "Gargoyle jewelry") is not
					// misreported to the agent as something being said.
					Actor* act = speaker ? speaker->as_actor() : nullptr;
					if (!act) {
						continue;    // not a character talking -> not speech
					}
					// Guard against an actor's own name label (rare) being
					// treated as speech.
					if (txt == speaker->get_name()) {
						continue;
					}
					std::string who = person_name(act);
					if (!afirst) {
						os << ',';
					}
					afirst = false;
					os << '{' << json_str("who", who) << ',' << json_str("said", txt);
					if (av) {
						const Tile_coord st = act->get_tile();
						const Tile_coord pt = av->get_tile();
						os << ',' << json_int("dx", st.tx - pt.tx);
						os << ',' << json_int("dy", st.ty - pt.ty);
					}
					os << '}';
				}
			}
		}
		os << ']';

		// The same, for everything said lately: most barks come and go while
		// the agent is walking, between two looks ("When do we eat?").
		os << ',' << "\"heard\":[";
		if (Effects_manager* eff = gwin->get_effects()) {
			bool hfirst = true;
			for (const auto& h : eff->get_heard()) {
				const auto obj = h.speaker.lock();
				if (!obj || h.msg == obj->get_name()) {
					continue;
				}
				os << (hfirst ? "" : ",") << '{' << json_int("seq", h.seq) << ',' << json_str("who", person_name(obj.get()))
				   << ',' << json_str("said", h.msg) << ',' << json_int("dx", h.dx) << ',' << json_int("dy", h.dy) << '}';
				hfirst = false;
			}
		}
		os << ']';

		// Who struck whom lately. Without it a fight is only people vanishing.
		os << ',' << "\"blows\":[";
		if (Effects_manager* eff = gwin->get_effects()) {
			bool bfirst = true;
			for (const auto& b : eff->get_blows()) {
				os << (bfirst ? "" : ",") << '{' << json_int("seq", b.seq) << ',' << json_str("who", b.who) << ','
				   << json_str("whom", b.whom) << ',' << json_int("points", b.points) << ',' << json_str("result", b.result)
				   << ',' << json_str("cause", b.cause) << ',' << json_int("dx", b.dx) << ',' << json_int("dy", b.dy) << ','
				   << json_int("tx", b.tx) << ',' << json_int("ty", b.ty) << '}';
				bfirst = false;
			}
		}
		os << ']';

		// Music started lately: a player hears it change. The names are the
		// engine's own (Combat_song); other tracks only have a number.
		if (g_teleports) {
			os << ",\"teleported\":{" << json_int("seq", g_teleports) << ',' << json_int("from_tx", g_teleport_from.tx) << ','
			   << json_int("from_ty", g_teleport_from.ty) << ',' << json_int("tx", g_teleport_to.tx) << ','
			   << json_int("ty", g_teleport_to.ty) << '}';
		}
		os << ',' << "\"music\":[";
		{
			static const std::map<int, const char*> songs{
					{ 9,   "battle over"},
                    {10,        "danger"},
                    {11,      "attacked"},
                    {12,      "attacked"},
					{15,       "victory"},
                    {16,      "run away"},
                    {18, "hidden danger"}
            };
			bool mfirst = true;
			for (const auto& m : MyMidiPlayer::get_track_log()) {
				const char* name = "";
				for (const auto& s : songs) {
					if (Audio::game_music(s.first) == m.num) {
						name = s.second;
					}
				}
				os << (mfirst ? "" : ",") << '{' << json_int("seq", m.seq) << ',' << json_int("track", m.num) << ','
				   << json_str("name", name) << ',' << json_int("tx", m.tx) << ',' << json_int("ty", m.ty) << '}';
				mfirst = false;
			}
		}
		os << ']';

		// In-game NOTEBOOK: the game's own quest journal (auto-populated as the
		// story advances when autonotes is on). A human player re-reads this;
		// surface it so the agent has the canonical record of plot progress.
		{
			std::vector<std::string> nb = Notebook_gump::get_all_text();
			os << ',' << "\"game_notebook\":[";
			bool nfirst = true;
			// Cap to the most recent entries to bound context.
			const size_t start = nb.size() > 30 ? nb.size() - 30 : 0;
			for (size_t i = start; i < nb.size(); ++i) {
				if (nb[i].empty()) {
					continue;
				}
				if (!nfirst) {
					os << ',';
				}
				nfirst = false;
				os << '"' << json_escape(nb[i]) << '"';
			}
			os << ']';
		}

		// Active numeric-input prompt (slider + checkmark), e.g. "how many?".
		Slider_gump* sg = Slider_gump::get_active();
		os << ',' << json_bool("number_prompt", sg != nullptr);
		if (sg) {
			os << ',' << json_int("number_min", sg->get_min());
			os << ',' << json_int("number_max", sg->get_max());
			os << ',' << json_int("number_current", sg->get_val());
		}

		os << '}';
		return os.str();
	}

	static void hold_time() {
		Game_window* gwin = Game_window::get_instance();
		g_hold_due        = false;
		if (g_held || !gwin || !gwin->get_main_actor()) {
			return;
		}
		gwin->get_main_actor()->stop();
		gwin->get_tqueue()->pause(Game::get_ticks());
		g_held = true;
	}

	static void run_time() {
		g_hold_due = false;
		if (!g_held) {
			return;
		}
		g_held = false;
		g_hold_why.clear();
		g_last_contact = Game::get_ticks();
		Game_window::get_instance()->get_tqueue()->resume(Game::get_ticks());
	}

	void party_attacked(const string& foe, const string& victim) {
		const uint32 now   = Game::get_ticks();
		const bool   fresh = !g_last_contact || now - g_last_contact > 8000;
		g_last_contact     = now;
		if (g_hold_armed && !g_held && fresh) {
			g_hold_why = foe + " attacks " + victim;
			g_hold_due = true;    // Not from in here: the queue is being run.
		}
	}

	void hold_tick(bool client_connected) {
		if (!client_connected) {
			run_time();
			g_hold_armed = false;
			return;
		}
		// The window lost the focus before we were listening: the game has been
		// paused since, and would be until somebody clicked on it.
		if (!Game_window::get_instance()->have_focus()) {
			Game_window::get_instance()->get_focus();
		}
		Usecode_machine* uc   = Game_window::get_instance()->get_usecode();
		Conversation*    conv = uc ? uc->get_conversation() : nullptr;
		if (g_hold_due && !(conv && conv->get_num_faces_on_screen() > 0)) {
			hold_time();
		}
	}

	string act(const string& action_json) {
		string type;
		if (!get_string(action_json, "type", type)) {
			return "{\"ok\":false,\"error\":\"missing action type\"}";
		}

		Game_window* gwin = Game_window::get_instance();
		if (!gwin) {
			return "{\"ok\":false,\"error\":\"no game window\"}";
		}
		if (type == "hold_on_attack") {
			g_hold_armed = true;
			return "{\"ok\":true}";
		}
		if (type == "hold") {
			hold_time();
			return "{\"ok\":true}";
		}
		// Looking something over takes no time; anything else lets it run on.
		if (type != "stop" && type != "save" && type != "screenshot" && type != "inventory" && type != "stats" && type != "play_music"
			&& type != "survey" && type != "survey_land") {
			run_time();
		}

		// IN A CONVERSATION, the game is paused and the ONLY valid actions are
		// conversation ones. If the model tries move/goto/open/etc. mid-dialog,
		// return a clear ERROR so it LEARNS to answer/continue/bye instead of
		// silently no-op'ing (which left it stuck with no feedback). Allowed
		// while talking: answer/continue/dismiss/set_number, plus harmless
		// wait and read-only/meta tools that don't move the world.
		if (g_llm_map_open && type == "dismiss") {
			type = "close";
		}
		if (g_llm_map_open && type != "close" && type != "wait" && type != "save"
			&& type != "screenshot" && type != "play_music") {
			return "{\"ok\":false,\"error\":\"you are holding your map open - "
				   "'close' it first\",\"map_open\":true}";
		}
		// One of the game's own menus (options, save/load) holds everything up
		// until it is closed. A number slider is such a window too, and has its
		// own action.
		Gump_manager* const gumps     = gwin->get_gump_man();
		const bool          menu_open = gumps && gumps->modal_gump_mode() && !Slider_gump::get_active();
		if (menu_open && type != "close" && type != "dismiss" && type != "wait" && type != "screenshot") {
			return "{\"ok\":false,\"error\":\"one of the game's own menus is open in front "
				   "of you - 'close' it first\"}";
		}
		// Knocked out, asleep or paralyzed, the Avatar can do nothing: the
		// game ignores a player's clicks then, so it ignores these too.
		{
			static const std::set<string> body{
					"attack",  "equip", "unequip", "heal",    "loot",
					"read",    "take",  "pickup",  "drop",   "goto",    "move",
					"open",    "use",   "unlock",  "use_key", "give",   "descend"};
			Actor* const me = gwin->get_main_actor();
			if (me && body.count(type) && !me->can_act()) {
				const int hp = me->get_property(static_cast<int>(Actor::health));
				return string("{\"ok\":false,\"cannot_act\":true,\"error\":\"you cannot ") + type
					   + ": you are "
					   + (me->is_dead() ? "dead"
						  : hp <= 0     ? "unconscious (health " + std::to_string(hp) + ")"
						  : me->get_flag(Obj_flags::paralyzed) ? "paralyzed"
															   : "asleep")
					   + "\"}";
			}
		}
		{
			Usecode_machine* uc = gwin->get_usecode();
			Conversation*    conv = uc ? uc->get_conversation() : nullptr;
			const bool in_convo = conv
					&& (conv->get_num_faces_on_screen() > 0
						|| conv->is_npc_text_pending());
			if (in_convo) {
				static const std::set<std::string> convo_ok = {
					"answer", "continue", "dismiss", "set_number", "wait",
					"inventory", "stats", "save", "screenshot", "play_music", "survey", "survey_land"};
				if (convo_ok.find(type) == convo_ok.end()) {
					const bool choices = conv->are_choices_active()
							&& conv->get_num_answers() > 0;
					if (!choices) {
						// No answer choices are up. Distinguish two cases with
						// the ACCURATE signal is_npc_text_pending():
						//  (a) NPC genuinely mid-speech (text pending) -> teach
						//      continue to advance it.
						//  (b) conversation effectively ENDED but a face-gump is
						//      lingering (no text pending, no choices) -> this is
						//      the deadlock that trapped 30+ gotos with "in
						//      conversation" while the observation said we were
						//      free. Clear it programmatically (init_faces removes
						//      the faces synchronously) and let the real action
						//      run this same turn.
						if (conv->is_npc_text_pending()) {
							return "{\"ok\":false,\"error\":\"the NPC is still speaking "
								   "(game paused) - '" + json_escape(type)
								   + "' does nothing. Reply {\\\"type\\\":"
								     "\\\"continue\\\"} to advance the dialogue.\","
								   "\"in_conversation\":true,\"must_use\":\"continue\"}";
						}
						conv->init_faces();    // dead gump -> clear faces now
						// fall through: run the requested action this turn
					} else {
						return "{\"ok\":false,\"error\":\"you are IN A CONVERSATION "
							   "(the game is paused) - '" + json_escape(type)
							   + "' does nothing here. Reply with {\\\"type\\\":"
							     "\\\"answer\\\",\\\"index\\\":<n>} to pick a topic, "
							     "or the \\\"bye\\\" option to leave.\","
							   "\"in_conversation\":true,\"must_use\":\"answer\"}";
					}
				}
			}
		}

		if (type == "wait") {
			// The party comes up to a waiting Avatar; by itself it only
			// follows while the Avatar walks.
			Main_actor* const me      = gwin->get_main_actor();
			const bool        talking = gwin->get_usecode() && gwin->get_usecode()->in_usecode();
			if (me && !talking && !gwin->in_combat() && !our_ship(gwin) && !me->is_moving()
				&& me->get_schedule_type() == Schedule::follow_avatar) {
				me->get_followers();
				// That goes straight at the Avatar and ends at the first wall:
				// whoever is far off looks for a way round.
				Party_manager* const party = gwin->get_party_man();
				for (int i = 0; i < party->get_count(); ++i) {
					Actor* const npc = gwin->get_npc(party->get_member(i));
					if (npc && npc->can_act() && npc->get_schedule_type() == Schedule::follow_avatar
						&& npc->distance(me) > 10) {
						npc->walk_path_to_tile(me->get_tile(), 100, 0, 3, 3);
					}
				}
			}
			return "{\"ok\":true,\"did\":\"wait\"}";
		}

		if (type == "wait_until") {
			// Advance the game clock to a target hour (0-23), e.g. wait for
			// morning so sleeping NPCs wake. Only advances forward (to today or
			// tomorrow at that hour). Default target = 7 (morning).
			Game_clock* clk = gwin->get_clock();
			if (!clk) {
				return "{\"ok\":false,\"error\":\"no clock\"}";
			}
			long target = 7;
			get_int(action_json, "hour", target);
			target = (target % 24 + 24) % 24;
			const int cur = clk->get_hour();
			int advance = static_cast<int>(target) - cur;
			if (advance <= 0) {
				advance += 24;    // next day
			}
			// Hour by hour, as the game's own clock does it: the day moves on at
			// midnight, people change what they are doing, wounds mend and the
			// party gets hungry. (Setting the hour alone sent the clock BACK
			// when the target was tomorrow.)
			// Nobody sits and starves: the wait ends when one of us gets very
			// hungry, so there is a chance to eat.
			clk->set_minute(0);
			std::string famished;
			int         passed = 0;
			while (passed < advance && famished.empty()) {
				clk->increment(60);
				passed++;
				gwin->mend_npcs();
				Actor*    party[16];
				const int cnt = gwin->get_party(party, 1);
				for (int j = 0; j < cnt; j++) {
					party[j]->use_food();
					if (party[j]->get_property(Actor::food_level) <= 4) {
						famished += (famished.empty() ? "" : ", ")
									+ (party[j] == gwin->get_main_actor() ? std::string("you") : person_name(party[j]));
					}
				}
			}
			clk->set_palette();    // refresh day/night lighting
			return std::string("{\"ok\":true,\"did\":\"wait_until\",") + json_int("hour", clk->get_hour()) + ","
				   + json_int("advanced_hours", passed) + (famished.empty() ? "" : "," + json_str("famished", famished)) + "}";
		}

		if (type == "save") {
			// Persist the game (writes gamedat / quicksave) so progress is not
			// lost when the instance is closed.
			try {
				gwin->write();
			} catch (...) {
				return "{\"ok\":false,\"error\":\"save failed\"}";
			}
			return "{\"ok\":true,\"did\":\"save\"}";
		}

		if (type == "stop") {
			gwin->stop_actor();
			return "{\"ok\":true,\"did\":\"stop\"}";
		}

		if (type == "key" || type == "press_key") {
			string keyname;
			if (!get_string(action_json, "key", keyname)) {
				return "{\"ok\":false,\"error\":\"missing key\"}";
			}
			SDL_Keycode kc = keycode_for(keyname);
			if (kc == 0) {
				return "{\"ok\":false,\"error\":\"unknown key\"}";
			}
			push_key(kc);
			return "{\"ok\":true,\"did\":\"key\",\"key\":\"" + json_escape(keyname) + "\"}";
		}

		// Semantic wrappers so the agent never deals with raw keyboard keys:
		//   continue -> advance an NPC's multi-page speech (a space press)
		//   dismiss  -> close/cancel a menu or popup (an escape press)
		if (type == "continue") {
			push_key(keycode_for("space"));
			return "{\"ok\":true,\"did\":\"continue\"}";
		}
		if (type == "dismiss") {
			// Only where something waits for it: with nothing open, Escape brings
			// up the game's own menu, Quit and all, and everything stops there.
			const bool talking = gwin->get_usecode() && gwin->get_usecode()->in_usecode();
			if (!menu_open && !g_waiting_for_click && !talking && !Slider_gump::get_active()
				&& !(gumps && gumps->showing_gumps(true))) {
				return "{\"ok\":false,\"error\":\"nothing is open to dismiss\"}";
			}
			push_key(keycode_for("escape"));
			return "{\"ok\":true,\"did\":\"dismiss\"}";
		}

		if (type == "answer") {
			Usecode_machine* uc   = gwin->get_usecode();
			Conversation*    conv = uc ? uc->get_conversation() : nullptr;
			if (!conv || !conv->are_choices_active() || conv->get_num_answers() <= 0) {
				return "{\"ok\":false,\"error\":\"no active conversation\"}";
			}
			int idx = -1;
			long li;
			string text;
			if (get_int(action_json, "index", li)) {
				idx = static_cast<int>(li);
			} else if (get_string(action_json, "text", text)) {
				idx = conv->locate_answer(text.c_str());
				for (int i = 0; idx < 0 && i < conv->get_num_answers(); ++i) {
					const string a = conv->get_answer(i);
					if (a.size() == text.size() && std::equal(a.begin(), a.end(), text.begin(), [](char x, char y) {
							return std::tolower(static_cast<unsigned char>(x)) == std::tolower(static_cast<unsigned char>(y));
						})) {
						idx = i;    // Capitals don't matter.
					}
				}
			}
			if (idx < 0 || idx >= conv->get_num_answers()) {
				const string what = text.empty() ? "answer number " + std::to_string(idx) : "'" + text + "'";
				return "{\"ok\":false," + json_str("error", what + " is not one of the answers on offer right now") + "}";
			}
			// The conversation input loop accepts keys '1'..'9' then 'a'..
			constexpr static const char keys[] = "123456789abcdefghijklmnopqrstuvwxyz";
			if (idx < static_cast<int>(sizeof(keys) - 1)) {
				push_key(static_cast<SDL_Keycode>(keys[idx]));
				return "{\"ok\":true,\"did\":\"answer\"," + json_int("index", idx) + "}";
			}
			return "{\"ok\":false,\"error\":\"answer index too large\"}";
		}

		if (type == "combat") {
			// "on" says which is wanted; a bare toggle drew the weapons of a party
			// already at peace, and the timid one ran off from nothing.
			long want = gwin->in_combat() ? 0 : 1;
			get_int(action_json, "on", want);
			if ((want != 0) != gwin->in_combat()) {
				ActionCombat(nullptr);
			}
			return std::string("{\"ok\":true,\"did\":\"combat\",") + json_bool("fighting", gwin->in_combat()) + "}";
		}

		if (type == "attack") {
			// Focus-attack a SPECIFIC creature (like a human clicking an enemy
			// to target it). Finds the target by name, else the nearest hostile
			// actor, sets it as the avatar's combat target, and turns combat
			// mode ON so the avatar engages it. params: {"name":"<who>"}
			// optional; omit to attack the nearest hostile.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			const Tile_coord at = av->get_tile();
			// A thing, by its tile: in combat a player breaks a locked chest or
			// door with a click on it.
			long thing_tx = -1;
			long thing_ty = -1;
			if (get_int(action_json, "tx", thing_tx) && get_int(action_json, "ty", thing_ty)) {
				Game_object_vector things;
				Game_object::find_nearby(things, at, -1, 12, 128);
				for (Game_object* thing : things) {
					const Tile_coord tt = thing ? thing->get_tile() : at;
					if (!thing || thing->as_actor() || tt.tx != thing_tx || tt.ty != thing_ty || thing->get_name().empty()
						|| (!wlow.empty() && lower(thing->get_name()).find(wlow) == std::string::npos)) {
						continue;
					}
					const int hp = thing->get_effective_obj_hp();
					if (!hp) {
						return "{\"ok\":false,\"error\":\"no blow can break the " + json_escape(thing->get_name()) + "\"}";
					}
					av->set_target(thing, true);
					if (!gwin->in_combat()) {
						ActionCombat(nullptr);
					}
					return "{\"ok\":true,\"did\":\"attack\"," + json_str("target", thing->get_name()) + ","
						   + json_int("strength", hp) + "}";
				}
			}
			std::vector<Actor*> npcs;
			gwin->get_nearby_npcs(npcs);
			Actor* best = nullptr;
			int    best_d = 1 << 30;
			for (Actor* npc : npcs) {
				if (!npc || npc == av || npc->is_dead() || npc->is_in_party()) {
					continue;
				}
				const std::string nm = person_name(npc);
				if (!wlow.empty()) {
					std::string nlow = nm;
					std::transform(nlow.begin(), nlow.end(), nlow.begin(), ::tolower);
					if (nlow.find(wlow) == std::string::npos) {
						continue;
					}
				} else {
					// No name given: only auto-pick HOSTILE creatures (evil or
					// chaotic alignment), so 'attack' doesn't assault townsfolk
					// (neutral/good).
					const int al = npc->get_effective_alignment();
					if (al != Actor::evil && al != Actor::chaotic) {
						continue;
					}
				}
				const Tile_coord ot = npc->get_tile();
				const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
				if (best_d < 0 || d < best_d) {
					best_d = d;
					best = npc;
				}
			}
			if (!best) {
				return "{\"ok\":false,\"error\":\"no "
					   + std::string(wlow.empty() ? "hostile creature" : "such target")
					   + " nearby to attack\"}";
			}
			const std::string tnm = person_name(best);
			// Target it and ensure combat mode is engaged so we actually fight.
			av->set_target(best, true);
			if (av->get_attack_mode() == Actor::flee) {
				return "{\"ok\":false,\"error\":\"your own combat mode is 'flee': you would run from the " + json_escape(tnm)
					   + ". Set it first: set_combat_mode with who=me\"}";
			}
			if (!gwin->in_combat()) {
				ActionCombat(nullptr);
			}
			return "{\"ok\":true,\"did\":\"attack\"," + json_str("target", tnm)
				   + "," + json_int("dist", best_d) + "}";
		}

		if (type == "set_combat_mode") {
			// Set how the avatar (and party), or the one named in "who", fights
			// when in combat. Names map to Exult's Attack_mode enum.
			string mode;
			get_string(action_json, "mode", mode);
			std::transform(mode.begin(), mode.end(), mode.begin(), ::tolower);
			static const std::map<std::string, Actor::Attack_mode> modes = {
				{"nearest", Actor::nearest}, {"weakest", Actor::weakest},
				{"strongest", Actor::strongest}, {"berserk", Actor::berserk},
				{"protect", Actor::protect}, {"defend", Actor::defend},
				{"flank", Actor::flank}, {"flee", Actor::flee},
				{"random", Actor::random}, {"manual", Actor::manual}};
			// The halo of the combat screen: the one whom "protect" is about.
			string ward;
			if (get_string(action_json, "protect", ward) && !ward.empty()) {
				const std::string wlow = lower(ward);
				Actor*            list[16];
				const int         cnt   = gwin->get_party(list, 1);
				Actor*            found = nullptr;
				for (int i = 0; i < cnt && !found; i++) {
					if (list[i] && (lower(person_name(list[i])).find(wlow) != std::string::npos
						|| (i == 0 && (wlow == "me" || wlow == "avatar")))) {
						found = list[i];
					}
				}
				if (!found) {
					return "{\"ok\":false,\"error\":\"'" + json_escape(ward) + "' is not in your party\"}";
				}
				for (int i = 0; i < cnt; i++) {
					if (list[i]) {
						list[i]->set_combat_protected(list[i] == found);
					}
				}
				if (mode.empty()) {
					return "{\"ok\":true,\"did\":\"set_combat_mode\"," + json_str("protect", person_name(found)) + "}";
				}
			}
			auto it = modes.find(mode);
			if (it == modes.end()) {
				return "{\"ok\":false,\"error\":\"unknown combat mode\"}";
			}
			Actor* cav = gwin->get_main_actor();
			string one;
			get_string(action_json, "who", one);
			if (!one.empty()) {
				const std::string olow = lower(one);
				Actor*            list[16];
				const int         cnt = gwin->get_party(list, 1);
				for (int i = 0; i < cnt; i++) {
					if (list[i]
						&& (lower(person_name(list[i])).find(olow) != std::string::npos
							|| (list[i] == cav && (olow == "me" || olow == "you" || olow == "avatar")))) {
						list[i]->set_attack_mode(it->second, true);
						return "{\"ok\":true,\"did\":\"set_combat_mode\"," + json_str("mode", mode) + ","
							   + json_str("who", person_name(list[i])) + "}";
					}
				}
				return "{\"ok\":false,\"error\":\"'" + json_escape(one) + "' is not in your party\"}";
			}
			if (cav) {
				cav->set_attack_mode(it->second, true);
			}
			// Apply to party members too so the whole group fights consistently.
			Party_manager* pm = gwin->get_party_man();
			if (pm) {
				for (int i = 0; i < pm->get_count(); ++i) {
					Game_object* m = gwin->get_npc(pm->get_member(i));
					if (Actor* ma = m ? m->as_actor() : nullptr) {
						ma->set_attack_mode(it->second, true);
					}
				}
			}
			return "{\"ok\":true,\"did\":\"set_combat_mode\"," + json_str("mode", mode) + "}";
		}

		if (type == "combat_pause") {
			ActionCombatPause(nullptr);
			return "{\"ok\":true,\"did\":\"combat_pause\"}";
		}

		if (type == "inventory") {
			// Report what the avatar is wearing (per slot) and carrying,
			// rather than just opening the (headless-useless) gump.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			static const struct {
				int         slot;
				const char* name;
			} slots[] = {
					{head, "head"},     {torso, "torso"},   {legs, "legs"},
					{feet, "feet"},     {lhand, "weapon"},  {rhand, "shield/hand"},
					{belt, "belt"},     {amulet, "amulet"}, {cloak, "cloak"},
					{gloves, "gloves"}, {lfinger, "ring"},  {rfinger, "other ring"},
					{quiver, "quiver"}, {back_2h, "back"}, {earrings, "ears"}, {backpack, "backpack"}};
			std::ostringstream inv;
			inv << "{\"ok\":true,\"did\":\"inventory\",\"worn\":{";
			bool wfirst = true;
			for (const auto& s : slots) {
				Game_object* it = av->get_readied(s.slot);
				if (it && !it->get_name().empty()) {
					if (!wfirst) {
						inv << ',';
					}
					wfirst = false;
					inv << '"' << s.name << "\":\"" << json_escape(it->get_name()) << '"';
				}
			}
			inv << "},\"carried\":[";
			// Everything in the backpack/held containers.
			bool  cfirst = true;
			int   ccount = 0;
			Container_game_object* pack = av->get_readied(backpack)
					? av->get_readied(backpack)->as_container()
					: nullptr;
			std::vector<Container_game_object*> stack;
			if (pack) {
				stack.push_back(pack);
			}
			while (!stack.empty() && ccount < 300) {
				Container_game_object* c = stack.back();
				stack.pop_back();
				Object_iterator it(c->get_objects());
				Game_object* inner;
				while ((inner = it.get_next()) != nullptr && ccount < 300) {
					if (!inner->get_name().empty()) {
						if (!cfirst) {
							inv << ',';
						}
						cfirst = false;
						inv << '"' << json_escape(inner->get_name()) << '"';
						++ccount;
					}
					if (Container_game_object* ic = inner->as_container()) {
						stack.push_back(ic);
					}
				}
			}
			inv << "]";
			// PARTY MEMBERS' inventories, so the agent can manage/transfer items
			// across the party (e.g. 'give bread to Iolo', or move gear to a
			// member who can use it). Compact: each member's carried item names.
			inv << ",\"party\":[";
			{
				Actor* plist[16];
				int pcount = gwin->get_party(plist, 0);   // 0 = exclude avatar
				bool pfirst = true;
				for (int pi = 0; pi < pcount; ++pi) {
					Actor* pm = plist[pi];
					if (!pm || pm == av) {
						continue;
					}
					if (!pfirst) { inv << ','; }
					pfirst = false;
					inv << sheet_of(pm);
				}
			}
			inv << "]}";
			return inv.str();
		}

		if (type == "close") {
			// Close any open gump (e.g. a searched body/container) - equivalent
			// to pressing the checkmark/close on the gump.
			if (g_llm_map_open) {
				// The map waits for a click anywhere: give it one.
				SDL_Event ev     = {};
				ev.type          = SDL_EVENT_MOUSE_BUTTON_DOWN;
				ev.button.button = SDL_BUTTON_LEFT;
				ev.button.down   = true;
				ev.button.x      = 10;
				ev.button.y      = 10;
				SDL_PushEvent(&ev);
				ev.type        = SDL_EVENT_MOUSE_BUTTON_UP;
				ev.button.down = false;
				SDL_PushEvent(&ev);
				return "{\"ok\":true,\"did\":\"close\",\"closed\":\"map\"}";
			}
			if (menu_open) {
				push_key(keycode_for("escape"));
				return "{\"ok\":true,\"did\":\"close\",\"closed\":\"game menu\"}";
			}
			Gump_manager* gm = gwin->get_gump_man();
			if (gm && gm->showing_gumps(true)) {
				gm->close_all_gumps();
				return "{\"ok\":true,\"did\":\"close\"}";
			}
			return "{\"ok\":true,\"did\":\"close\",\"note\":\"nothing open\"}";
		}

		if (type == "equip") {
			// Ready (wear/wield) a named item. Looks in the avatar's inventory
			// and nearby containers; add_readied() auto-places it in the correct
			// slot based on the item's ready-type.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			if (!get_string(action_json, "name", want)) {
				return "{\"ok\":false,\"error\":\"missing name\"}";
			}
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			// An exact name first: "bow" is not the triple crossbow.
			bool exact   = true;
			auto matches = [&](Game_object* o) {
				std::string l = o->get_name();
				std::transform(l.begin(), l.end(), l.begin(), ::tolower);
				return !l.empty() && (exact ? l == wlow : l.find(wlow) != std::string::npos);
			};
			// On whom: the Avatar, or a companion ("who").
			Actor* const leader = av;
			string       who;
			if (get_string(action_json, "who", who) && !who.empty() && lower(who) != "me" && lower(who) != "avatar") {
				av = companion(gwin, lower(who));
				if (!av) {
					return "{\"ok\":false,\"error\":\"no companion called '" + json_escape(who) + "'\"}";
				}
				if (!with_us(leader, av)) {
					return "{\"ok\":false,\"error\":\"" + json_escape(person_name(av)) + " is too far away\"}";
				}
			}
			// Search: the wearer's own things first, then yours, then nearby.
			std::vector<Container_game_object*> roots;
			roots.push_back(av);    // Actor is-a container
			if (av != leader) {
				roots.push_back(leader);
			}
			const Tile_coord   at = av->get_tile();
			Game_object_vector nearobjs;
			Game_object::find_nearby(nearobjs, at, -1, 3, 128);
			for (Game_object* o : nearobjs) {
				// Not what a bystander is carrying - only companions' packs.
				if (o && o != av
					&& (!o->as_actor() || o->get_flag(Obj_flags::in_party))) {
					if (Container_game_object* c = o->as_container()) {
						roots.push_back(c);
					}
				}
			}
			Game_object* found = nullptr;
			std::string  worn_by;    // Someone else has it on: not ours to strip.
			const size_t nroots = roots.size();
			for (size_t pass = 0; pass < 2 * nroots; ++pass) {
				Container_game_object* const root = roots[pass % nroots];
				exact                             = pass < nroots;
				if (pass >= nroots && !worn_by.empty()) {
					break;    // The very thing is there, on someone else.
				}
				std::vector<Container_game_object*> stk{root};
				while (!stk.empty() && !found) {
					Container_game_object* c = stk.back();
					stk.pop_back();
					Object_iterator it(c->get_objects());
					Game_object* inner;
					while ((inner = it.get_next()) != nullptr) {
						if (matches(inner)) {
							Actor* const wearer = c->as_actor();
							if (wearer && wearer != av && wearer->find_readied(inner) >= 0) {
								worn_by = wearer == leader ? "you" : person_name(wearer);
								continue;
							}
							found = inner;
							break;
						}
						if (Container_game_object* ic = inner->as_container()) {
							stk.push_back(ic);
						}
					}
				}
				if (found) {
					break;
				}
			}
			if (!found) {
				return "{\"ok\":false,\"error\":\""
					   + (worn_by.empty() ? std::string("item not found to equip")
										  : "the only '" + json_escape(want) + "' within reach is worn by " + json_escape(worn_by)
													+ " - unequip it first")
					   + "\"}";
			}
			const std::string nm = found->get_name();
			// Detach and ready it. Try each real equip slot; add_readied()
			// validates that the item fits, so the first accepted slot is the
			// correct one. Fall back to carrying it if none accept.
			Game_object_shared keep;
			found->remove_this(&keep);
			// Where it belongs comes first, and what is worn there goes into
			// the pack: a sword ended up on the belt beside a dagger in hand.
			{
				int best = -1;
				int alt1 = -1;
				int alt2 = -1;
				av->get_prefered_slots(found, best, alt1, alt2);
				if (best == both_hands) {
					best = lhand;
					// A shield is in the way, and the thing went on the belt.
					if (Game_object* const other = av->get_readied(rhand)) {
						Game_object_shared other_keep;
						other->remove_this(&other_keep);
						if (!stow(av, other)) {
							other->set_invalid();
							other->move(at.tx, at.ty, at.tz);
						}
					}
				}
				if (best >= 0 && best != backpack && best <= ucont) {
					Game_object*       old = av->get_readied(best);
					Game_object_shared old_keep;
					if (old) {
						old->remove_this(&old_keep);
					}
					const bool on = av->add_readied(found, best, false, false);
					if (old && !(on ? stow(av, old) : av->add_readied(old, best, true, true))) {
						old->set_invalid();
						old->move(at.tx, at.ty, at.tz);
					}
					if (on) {
						return "{\"ok\":true,\"did\":\"equip\",\"who\":\"" + std::string(av == leader ? "you" : json_escape(person_name(av)))
							   + "\",\"item\":\"" + json_escape(nm) + "\",\"slot\":"
							   + std::to_string(best)
							   + (old ? ",\"note\":\"put away: " + json_escape(old->get_name()) + "\"" : std::string()) + "}";
					}
				}
			}
			static const int try_slots[] = {rhand, lhand, head, torso, legs, feet,
											belt, amulet, cloak, gloves, lfinger,
											rfinger, quiver, backpack};
			for (int s : try_slots) {
				if (!av->get_readied(s) && av->add_readied(found, s, false, false)) {
					return "{\"ok\":true,\"did\":\"equip\",\"item\":\"" + json_escape(nm)
						   + "\",\"slot\":" + std::to_string(s)
						   + (s == belt ? ",\"note\":\"it hangs on the belt, not in hand\"" : "") + "}";
				}
			}
			if (av->add(found, false, true)) {
				return "{\"ok\":false,\"error\":\"could not wear '" + json_escape(nm)
					   + "'; kept in pack\"}";
			}
			found->set_invalid();
			found->move(at.tx, at.ty, at.tz);
			return "{\"ok\":false,\"error\":\"could not equip '" + json_escape(nm) + "'\"}";
		}

		// The agent's maps: the view it has, and the country it has seen.
		if (type == "survey" || type == "survey_land") {
			Actor* const av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			if (type == "survey") {
				return survey_view(
						av, std::clamp((gwin->get_width() / c_tilesize - 1) / 2, 4, 24),
						std::clamp((gwin->get_height() / c_tilesize - 1) / 2, 4, 16));
			}
			long   x0 = 0;
			long   y0 = 0;
			long   w  = 0;
			long   h  = 0;
			string seen;
			if (!get_int(action_json, "x0", x0) || !get_int(action_json, "y0", y0) || !get_int(action_json, "w", w)
				|| !get_int(action_json, "h", h) || !get_string(action_json, "seen", seen) || w < 1 || h < 1 || w > 128
				|| h > 128 || seen.size() != static_cast<size_t>(w * h)) {
				return "{\"ok\":false,\"error\":\"survey_land needs x0, y0, w, h and seen\"}";
			}
			return survey_land(av, x0, y0, w, h, seen);
		}

		if (type == "set_player_name") {
			// One-time repair: a save whose hero is named "Avatar" cannot answer
			// "by what name art thou called?" (Tseramed), because the name and
			// the title are then one and the same reply. Sets NPC 0's own name.
			Actor* av = gwin->get_main_actor();
			string name;
			if (!av || !get_string(action_json, "name", name)) {
				return "{\"ok\":false,\"error\":\"set_player_name needs a name\"}";
			}
			const bool fine = !name.empty() && name.size() <= 15
					&& std::all_of(name.begin(), name.end(), [](unsigned char c) {
						   return std::isalpha(c) || c == ' ';
					   });
			if (!fine || lower(name) == "avatar") {
				return "{\"ok\":false,\"error\":\"a name is 1-15 letters, and not 'Avatar'\"}";
			}
			const string was = av->get_npc_name();
			av->set_npc_name(name.c_str());
			return "{\"ok\":true,\"did\":\"set_player_name\",\"was\":\"" + json_escape(was)
				   + "\",\"now\":\"" + json_escape(av->get_npc_name()) + "\"}";
		}
		if (type == "stats") {
			int p[1] = {-1};
			ActionStats(p);
			return "{\"ok\":true,\"did\":\"stats\"}";
		}

		if (type == "heal") {
			// Only the non-blocking path: try to apply a bandage.  (The full
			// ActionUseHealingItems also falls back to a click-to-target
			// potion, which would block the agent, so we avoid it here.)
			const bool ok = gwin->activate_item(827);    // bandage
			return ok ? "{\"ok\":true,\"did\":\"heal\",\"item\":\"bandage\"}"
					  : "{\"ok\":false,\"error\":\"no bandage in party\"}";
		}

		if (type == "loot") {
			// LOOT: take ALL takeable items from a specific container/body into
			// inventory. Convenience for "empty this whole chest"; the prompt
			// steers the agent to prefer deliberate per-item "take" instead.
			// Targeting mirrors "open": {"name":...} or {"tx,ty"}/{"dx,dy"},
			// else nearest container/body. (There is NO "search" action.)
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			const Tile_coord at = av->get_tile();
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			long wtx = -1, wty = -1;
			bool have_xy = get_int(action_json, "tx", wtx) && get_int(action_json, "ty", wty);
			if (!have_xy) {
				long dx = 0, dy = 0;
				if (get_int(action_json, "dx", dx) && get_int(action_json, "dy", dy)) {
					wtx = at.tx + dx; wty = at.ty + dy; have_xy = true;
				}
			}
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, 4, 128);
			Game_object* best   = nullptr;
			int          best_d = 1 << 30;
			for (Game_object* obj : objs) {
				if (!obj) { continue; }
				const Shape_info& info = obj->get_info();
				const bool is_container = info.get_shape_class() == Shape_info::container;
				Actor* act = obj->as_actor();
				const bool is_dead_actor = act && act->is_dead();
				if (!info.is_body_shape() && !is_container && !is_dead_actor) {
					continue;
				}
				// By its name, or as the state calls it: "fighter body".
				if (!wlow.empty() && lower(obj->get_name()).find(wlow) == std::string::npos
					&& lower(agent_obj_name(obj)).find(wlow) == std::string::npos) {
					continue;
				}
				const Tile_coord ot = obj->get_tile();
				if (have_xy && (std::abs(ot.tx - (int)wtx) + std::abs(ot.ty - (int)wty) > 2)) {
					continue;
				}
				const int d = 2 * (std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty)) + holds_nothing(obj);
				if (best_d < 0 || d < best_d) { best_d = d; best = obj; }
			}
			if (!best) {
				return "{\"ok\":false,\"error\":\"no container or body to loot "
					   "(name one, give tx,ty, or stand next to it)\"}";
			}
			const std::string nm = best->get_name();
			{
				std::string llow = nm;
				std::transform(llow.begin(), llow.end(), llow.begin(), ::tolower);
				if (llow.find("locked") != std::string::npos) {
					return "{\"ok\":false,\"error\":\"the " + json_escape(nm)
						   + " is LOCKED. Try 'unlock' (uses a key you carry) or a "
						     "lockpick on it.\",\"locked\":true}";
				}
			}
			std::string  why;
			Actor* const taker = pack_for(gwin, av, action_json, why);
			if (!taker) {
				return "{\"ok\":false,\"error\":\"" + json_escape(why) + "\"}";
			}
			best->activate();    // ensure it's open
			Container_game_object* cont = best->as_container();
			std::string left;        // what stays, and why: two suits of plate
			std::string why_left;    // were left on their dead without a word.
			std::string took;
			int         took_n = 0;
			if (cont) {
				// Bags and chests in there are emptied too, unless locked.
				Game_object_vector contents;
				within_reach_in(cont, contents);
				for (Game_object* it : contents) {
					if (!it) { continue; }
					const std::string inm = it->get_name();
					Game_object_shared keep;
					it->remove_this(&keep);
					if (put_in_pack(taker, it)) {
						if (took_n < 12) {
							if (took_n) { took += ", "; }
							took += inm;
						}
						++took_n;
					} else {
						if (why_left.empty()) {
							why_left = why_not_carried(taker, it);
						}
						left += (left.empty() ? "" : ", ") + inm;
						cont->add(it, true);
					}
				}
			}
			if (took_n > 0 || !left.empty()) {
				return "{\"ok\":true,\"did\":\"loot\",\"target\":\""
					   + json_escape(nm) + "\",\"looted\":\"" + json_escape(took)
					   + "\",\"count\":" + std::to_string(took_n)
					   + (taker == av ? "" : "," + json_str("to", person_name(taker)))
					   + (left.empty() ? "" : "," + json_str("left", left) + "," + json_str("why_left", why_left)) + "}";
			}
			return "{\"ok\":true,\"did\":\"loot\",\"target\":\""
				   + json_escape(nm) + "\",\"looted\":\"\",\"empty\":true}";
		}

		if (type == "read") {
			// Read the nearest SIGN / readable object (a human double-clicks it).
			// Activating a sign fires its usecode, which shows floating text; we
			// capture that text and return it. Optional "name" to disambiguate.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			const Tile_coord   at = av->get_tile();
			Game_object_vector objs;
			// A sign can be read from across the screen (the player double-
			// clicks it wherever it hangs); 4 tiles missed signs hanging a
			// few tiles off the road.
			Game_object::find_nearby(objs, at, -1, 12, 128);
			// The one at the tile given, where there are several.
			long read_tx = at.tx;
			long read_ty = at.ty;
			get_int(action_json, "tx", read_tx);
			get_int(action_json, "ty", read_ty);
			Game_object* best   = nullptr;
			int          best_d = 1 << 30;
			for (Game_object* obj : objs) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				std::string nm = obj->get_name();
				if (nm.empty()) {
					continue;
				}
				std::string nlow = nm;
				std::transform(nlow.begin(), nlow.end(), nlow.begin(), ::tolower);
				// A "read" target is a sign/plaque/marker by default, or any
				// object matching the requested name.
				const bool is_signish = nlow.find("sign") != std::string::npos
						|| nlow.find("plaque") != std::string::npos
						|| nlow.find("placard") != std::string::npos
						|| nlow.find("marker") != std::string::npos
						|| nlow.find("tombstone") != std::string::npos
						|| nlow.find("grave") != std::string::npos;
				if (!wlow.empty()) {
					if (nlow.find(wlow) == std::string::npos) {
						continue;
					}
				} else if (!is_signish) {
					continue;
				}
				const Tile_coord ot = obj->get_tile();
				const int d = std::abs(ot.tx - static_cast<int>(read_tx)) + std::abs(ot.ty - static_cast<int>(read_ty));
				if (best_d < 0 || d < best_d) {
					best_d = d;
					best   = obj;
				}
			}
			// Papers in a desk or chest before us that isn't locked: tx,ty is the
			// desk. "which" tells several of the same name apart, from 1.
			long which = 1;
			get_int(action_json, "which", which);
			int inside = 0;
			for (Game_object* obj : objs) {
				Container_game_object* const box = obj && !obj->as_actor() ? obj->as_container() : nullptr;
				const Tile_coord             bt  = obj ? obj->get_tile() : at;
				if (!box || wlow.empty() || bt.tx != read_tx || bt.ty != read_ty || bt.distance(at) > 8
					|| lower(obj->get_name()).find("locked") != std::string::npos) {
					continue;
				}
				Game_object_vector things;
				box->get_objects(things, c_any_shapenum, c_any_qual, c_any_framenum);
				for (Game_object* thing : things) {
					if (thing && lower(thing->get_name()).find(wlow) != std::string::npos && ++inside == which) {
						best = thing;
					}
				}
			}
			if (!best) {
				// FALLBACK: no readable object in the world nearby - look in the
				// avatar's OWN pack. A human can open a book/scroll/letter they
				// are carrying and read it. Scan the backpack recursively for a
				// name match, or (no name given) any readable-looking item.
				Container_game_object* pk = av->get_readied(backpack)
						? av->get_readied(backpack)->as_container() : nullptr;
				std::vector<Container_game_object*> rst;
				if (pk) { rst.push_back(pk); }
				int rc = 0;
				while (!rst.empty() && rc < 60 && !best) {
					Container_game_object* c = rst.back();
					rst.pop_back();
					Object_iterator it(c->get_objects());
					Game_object* inner;
					while ((inner = it.get_next()) != nullptr && rc < 60) {
						++rc;
						std::string inm = inner->get_name();
						if (inm.empty()) {
							if (Container_game_object* ic = inner->as_container()) {
								rst.push_back(ic);
							}
							continue;
						}
						std::string ilow = inm;
						std::transform(
								ilow.begin(), ilow.end(), ilow.begin(), ::tolower);
						bool match = false;
						if (!wlow.empty()) {
							match = ilow.find(wlow) != std::string::npos;
						} else {
							match = ilow.find("book") != std::string::npos
									|| ilow.find("scroll") != std::string::npos
									|| ilow.find("document") != std::string::npos
									|| ilow.find("parchment") != std::string::npos
									|| ilow.find("paper") != std::string::npos
									|| ilow.find("letter") != std::string::npos
									|| ilow.find("note") != std::string::npos
									|| ilow.find("journal") != std::string::npos
									|| ilow.find("diary") != std::string::npos
									|| ilow.find("tome") != std::string::npos
									|| ilow.find("map") != std::string::npos;
						}
						if (match) {
							best = inner;
							break;
						}
						if (Container_game_object* ic = inner->as_container()) {
							rst.push_back(ic);
						}
					}
				}
			}
			if (!best) {
				return "{\"ok\":false,\"error\":\"no sign/readable object nearby\"}";
			}
			const std::string nm = best->get_name();
			// Reading a sign runs usecode that shows a MODAL text gump and waits
			// for a click (Get_click). We (a) clear the captured-text global,
			// (b) pre-inject a click so the modal dismisses itself immediately,
			// then (c) activate the sign. display_runes fills the global with
			// the sign's text as it builds the gump, so we can return it even
			// though the gump auto-closes. (A sign is a modal you click off.)
			extern std::string g_llm_last_sign_text;
			g_llm_last_sign_text.clear();
			// Inject a left mouse click so the modal Get_click returns at once.
			push_click();
			g_llm_late_target = nm;
			best->activate();    // shows the sign, caches text, click dismisses it
			const std::string text = g_llm_last_sign_text;
			return "{\"ok\":true,\"did\":\"read\",\"target\":\""
				   + json_escape(nm) + "\",\"text\":\"" + json_escape(text) + "\"}";
		}

		if (type == "pickup") {
			// Take the nearest takeable world object (optionally matching a
			// name) into the avatar's inventory.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);

			const Tile_coord   at = av->get_tile();
			Game_object_vector objs;
			// Reach a bit further than before (was 3): items shown in the
			// observation (radius up to 12) were often just out of pickup
			// range, causing "no takeable object nearby" even though the agent
			// could see them. 6 tiles is a reasonable arm's reach for a tile
			// game and matches how the pathfinder gets you adjacent.
			Game_object::find_nearby(objs, at, -1, 6, 128);
			Game_object* best   = nullptr;
			int          best_d = 1 << 30;
			for (Game_object* obj : objs) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				const Shape_info& info = obj->get_info();
				// Skip fixed scenery: doors, furniture-like, buildings.
				if (info.is_door()) {
					continue;
				}
				const std::string nm = obj->get_name();
				if (nm.empty()) {
					continue;
				}
				if (!wlow.empty()) {
					std::string nlow = nm;
					std::transform(nlow.begin(), nlow.end(), nlow.begin(), ::tolower);
					if (nlow.find(wlow) == std::string::npos) {
						continue;
					}
				}
				const Tile_coord ot = obj->get_tile();
				const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty)
							  // A loose one before one that is fixed or grows there.
							  + (obj->is_dragable() ? 0 : 1000);
				if (best_d < 0 || d < best_d) {
					best_d = d;
					best   = obj;
				}
			}
			if (!best) {
				return "{\"ok\":false,\"error\":\"no takeable object nearby\"}";
			}
			const std::string nm = best->get_name();
			// Ownership: report theft if the loose item is someone's property,
			// same as 'take' (consequences, not prohibitions).
			if (!best->is_dragable()) {
				// Exult's own "can this be picked up" test. Without it the agent
				// took the murder victim's corpse (4 times) - the crime scene.
				return "{\"ok\":false,\"error\":\"the " + json_escape(best->get_name())
					   + " can't be picked up - it's fixed in place or far too "
					     "heavy.\"}";
			}
			const bool stolen = !best->get_flag(Obj_flags::okay_to_take);
			// Detach from the world, keeping a shared ref alive, then add to
			// the avatar's inventory.
			Game_object_shared keep;
			best->remove_this(&keep);
			if (put_in_pack(av, best)) {
				std::string r = "{\"ok\":true,\"did\":\"pickup\",\"item\":\""
								+ json_escape(nm) + "\"";
				if (stolen) {
					r += ",\"stolen\":true,\"owned\":true";
					r += ",\"warning\":\"You picked up someone's property - this "
						 "is theft. A nearby owner/guard who saw it may confront "
						 "you. It may also be a needed quest/nav item; you may "
						 "drop it to return it.\"";
				}
				r += "}";
				return r;
			}
			// Couldn't carry it - drop it back where the avatar stands.
			best->set_invalid();
			best->move(at.tx, at.ty, at.tz);
			return "{\"ok\":false,\"error\":\"could not carry '" + json_escape(nm) + "': "
				   + why_not_carried(av, best) + "\"}";
		}

		if (type == "take") {
			// Take an item from a nearby container/body (searching recursively
			// through bags) into the avatar's inventory. Optional {name} picks
			// a specific item; otherwise takes the first item found.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			const Tile_coord   at = av->get_tile();
			// The spot named for it: without this the nearest one of that name
			// was taken, and that was the abbey's bulb, not the free one beside.
			long       want_tx = -1;
			long       want_ty = -1;
			const bool placed  = get_int(action_json, "tx", want_tx) && get_int(action_json, "ty", want_ty);
			const auto off     = [&](const Tile_coord& t) {
                return std::max(std::abs(t.tx - static_cast<int>(want_tx)), std::abs(t.ty - static_cast<int>(want_ty)));
			};
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, 3, 128);
			// Gather all containers nearby (bodies, bags, chests).
			std::vector<Container_game_object*> conts;
			for (Game_object* obj : objs) {
				// A living person is a container too (they carry things): not
				// one to take from. "take key" found the key already in the
				// Avatar's own pack, reported success, and left the key on
				// the floor where it lay.
				if (obj && !obj->as_actor()) {
					if (Container_game_object* c = obj->as_container(); c && !is_locked_box(obj)) {
						conts.push_back(c);
					}
				}
			}
			Game_object* found = nullptr;
			if (placed) {
				Game_object_vector there;
				Game_object::find_nearby(there, at, -1, 6, 128);
				for (Game_object* obj : there) {
					if (obj && !obj->as_actor() && !obj->get_info().is_door() && !obj->as_container()
						&& off(obj->get_tile()) == 0 && !obj->get_name().empty()
						&& (wlow.empty() || lower_name(obj).find(wlow) != std::string::npos)) {
						found = obj;
						break;
					}
				}
			}
			// Walk the container tree to find a matching item.
			for (Container_game_object* root : conts) {
				if (found) {
					break;
				}
				std::vector<Container_game_object*> stack{root};
				while (!stack.empty() && !found) {
					Container_game_object* c = stack.back();
					stack.pop_back();
					Object_iterator it(c->get_objects());
					Game_object* inner;
					while ((inner = it.get_next()) != nullptr) {
						const std::string inm = inner->get_name();
						bool match = !inm.empty();
						if (match && !wlow.empty()) {
							std::string l = inm;
							std::transform(l.begin(), l.end(), l.begin(), ::tolower);
							match = l.find(wlow) != std::string::npos;
						}
						if (match) {
							found = inner;
							break;
						}
						if (Container_game_object* ic = inner->as_container(); ic && !is_locked_box(inner)) {
							stack.push_back(ic);
						}
					}
				}
				if (found) {
					break;
				}
			}
			if (!found) {
				// FALLBACK: the item isn't inside a container - it may be a
				// LOOSE object lying on the ground or on a table/shelf (e.g. a
				// key, a coin, a book). Scan nearby world objects the same way
				// 'pickup' does, so 'take' works for loose items too and the
				// agent needn't know which verb to use.
				Game_object_vector wobjs;
				Game_object::find_nearby(wobjs, at, -1, 6, 128);
				int wbest_d = 1 << 30;
				for (Game_object* obj : wobjs) {
					if (!obj || obj->as_actor()) {
						continue;
					}
					const Shape_info& info = obj->get_info();
					if (info.is_door() || obj->as_container()) {
						continue;    // doors/containers handled elsewhere
					}
					const std::string inm = obj->get_name();
					if (inm.empty()) {
						continue;
					}
					if (!wlow.empty()) {
						std::string l = inm;
						std::transform(l.begin(), l.end(), l.begin(), ::tolower);
						if (l.find(wlow) == std::string::npos) {
							continue;
						}
					}
					const Tile_coord ot = obj->get_tile();
					// One that is free to take before one that is somebody's.
					const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty)
								  + (obj->get_flag(Obj_flags::okay_to_take) ? 0 : 1000);
					if (d < wbest_d) {
						wbest_d = d;
						found   = obj;
					}
				}
			}
			if (!found && !wlow.empty()) {
				// Laid caltrops are an egg to the engine, which the searches
				// above pass over; a player simply drags them up.
				int hbest = 1 << 30;
				for (int y = -3; y <= 3; ++y) {
					for (int x = -3; x <= 3; ++x) {
						const Tile_coord t((at.tx + x + c_num_tiles) % c_num_tiles, (at.ty + y + c_num_tiles) % c_num_tiles, at.tz);
						Egg_object* const f = harm_at(t);
						const int         d = std::abs(x) + std::abs(y);
						if (f && f->is_dragable() && d < hbest && lower_name(f).find(wlow) != std::string::npos) {
							hbest = d;
							found = f;
						}
					}
				}
			}
			if (!found) {
				// Not in reach. But is the named item VISIBLE farther away? If
				// so, tell the agent exactly that (distance + compass dir) so it
				// can decide to walk closer first - rather than a vague failure.
				if (!wlow.empty()) {
					Game_object_vector far_objs;
					Game_object::find_nearby(far_objs, at, -1, 24, 128);
					Game_object* fbest = nullptr;
					int fbest_d = 1 << 30;
					for (Game_object* obj : far_objs) {
						if (!obj || obj->as_actor()) {
							continue;
						}
						std::string l = obj->get_name();
						if (l.empty()) {
							continue;
						}
						std::transform(l.begin(), l.end(), l.begin(), ::tolower);
						// match loose item OR a container that holds it
						bool hit = l.find(wlow) != std::string::npos;
						if (hit) {
							const Tile_coord ot = obj->get_tile();
							const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
							if (d < fbest_d) {
								fbest_d = d;
								fbest = obj;
							}
						}
					}
					Tile_coord ot = fbest ? fbest->get_tile() : at;
					// Laid caltrops, which the search above passes over.
					for (int y = -20; y <= 20; ++y) {
						for (int x = -20; x <= 20; ++x) {
							const Tile_coord t((at.tx + x + c_num_tiles) % c_num_tiles, (at.ty + y + c_num_tiles) % c_num_tiles, at.tz);
							const int        d = std::abs(x) + std::abs(y);
							Egg_object* const f = d < fbest_d ? harm_at(t) : nullptr;
							if (f && f->is_dragable() && lower_name(f).find(wlow) != std::string::npos) {
								fbest_d = d;
								fbest   = f;
								ot      = t;
							}
						}
					}
					if (fbest) {
						const int ddx = ot.tx - at.tx, ddy = ot.ty - at.ty;
						std::string dir;
						if (ddy < -1) dir += "north";
						else if (ddy > 1) dir += "south";
						if (ddx > 1) dir += (dir.empty() ? "east" : "east");
						else if (ddx < -1) dir += (dir.empty() ? "west" : "west");
						std::ostringstream fe;
						fe << "{\"ok\":false,\"error\":\"'" << json_escape(wlow)
						   << "' is TOO FAR to take (" << fbest_d << " tiles "
						   << (dir.empty() ? "away" : dir)
						   << "). Walk closer first: goto tile ("
						   << ot.tx << "," << ot.ty << ") or move toward it, then "
						   << "take again. You must be within ~1 tile of it.\","
						   << json_int("target_tx", ot.tx) << ','
						   << json_int("target_ty", ot.ty) << ','
						   << json_int("dist", fbest_d) << "}";
						return fe.str();
					}
				}
				return "{\"ok\":false,\"error\":\"no such item in a nearby "
					   "container or on the ground within reach\"}";
			}

			if (!found->is_dragable()) {
				// Exult's own "can this be picked up" test. Without it the agent
				// took the murder victim's corpse (4 times) - the crime scene.
				return "{\"ok\":false,\"error\":\"the " + json_escape(found->get_name())
					   + " can't be picked up - it's fixed in place or far too "
					     "heavy.\"}";
			}
			const std::string nm = found->get_name();
			// Ownership: an item NOT flagged okay_to_take is someone's property;
			// taking it is THEFT (a human sees goods in a shop/home and knows
			// they belong to someone). Report it so the agent can weigh the
			// consequence - we do NOT block it (consequences, not prohibitions).
			const bool stolen = !found->get_flag(Obj_flags::okay_to_take);
			std::string  why;
			Actor* const taker = pack_for(gwin, av, action_json, why);
			if (!taker) {
				return "{\"ok\":false,\"error\":\"" + json_escape(why) + "\"}";
			}
			Game_object_shared keep;
			found->remove_this(&keep);
			if (put_in_pack(taker, found)) {
				std::string r = "{\"ok\":true,\"did\":\"take\",\"item\":\""
								+ json_escape(nm) + "\"" + (taker == av ? "" : "," + json_str("to", person_name(taker)));
				if (stolen) {
					r += ",\"stolen\":true,\"owned\":true";
					r += ",\"warning\":\"You TOOK someone's property (it was not "
						 "free to take) - this is theft. If a nearby owner/guard "
						 "witnessed it they may confront or attack you. Some items "
						 "are also needed for quests or navigation; consider "
						 "whether you actually need this before parting with it. "
						 "You may drop it to return it.\"";
				}
				r += "}";
				return r;
			}
			// Couldn't carry it - drop at feet so it isn't lost.
			found->set_invalid();
			found->move(at.tx, at.ty, at.tz);
			return "{\"ok\":false,\"error\":\"could not carry '" + json_escape(nm) + "': "
				   + why_not_carried(taker, found) + "\"}";
		}

		if (type == "drop" || type == "unequip") {
			// drop: put a carried/worn item on the ground at your feet.
			// unequip: move a worn item back into your pack (not the ground).
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			if (!get_string(action_json, "name", want)) {
				return "{\"ok\":false,\"error\":\"missing name\"}";
			}
			// Whose: the Avatar's own, or a companion's who stands in reach (a
			// player can drag things out of a companion's hands too).
			const std::string wlow = lower(want);
			Actor*            holder = av;
			string            from;
			if ((get_string(action_json, "from", from) || get_string(action_json, "who", from)) && !from.empty()
				&& lower(from) != "me" && lower(from) != "avatar") {
				holder = companion(gwin, lower(from));
				if (!holder) {
					return "{\"ok\":false,\"error\":\"no companion called '" + json_escape(from) + "'\"}";
				}
				if (!with_us(av, holder)) {
					return "{\"ok\":false,\"error\":\"" + json_escape(person_name(holder))
						   + " is too far away\"}";
				}
			}
			Game_object* found = carried_item(holder, wlow, type == "drop");
			if (!found) {
				if (holder != av) {
					return "{\"ok\":false,\"error\":\"" + json_escape(person_name(holder)) + " is not carrying '"
						   + json_escape(want) + "'\"}";
				}
				return not_carrying(gwin, json_escape(wlow));
			}
			// Where: at the feet, or on a tile in reach.
			Tile_coord spot   = av->get_tile();
			long       tx     = -1;
			long       ty     = -1;
			const bool chosen = type == "drop" && get_int(action_json, "tx", tx) && get_int(action_json, "ty", ty);
			if (chosen) {
				const Shape_info& info  = found->get_info();
				const int         frame = found->get_framenum();
				const int         xs    = info.get_3d_xtiles(frame);
				const int         ys    = info.get_3d_ytiles(frame);
				const int         base  = av->get_lift();
				bool              fits  = false;
				bool              reach = false;
				for (int lift = base; lift <= base + 5 && !(fits && reach); lift++) {
					int rest = lift;
					fits     = !Map_chunk::is_blocked(
                            info.get_3d_height(), lift, static_cast<int>(tx) - xs + 1, static_cast<int>(ty) - ys + 1, xs, ys,
                            rest, MOVE_WALK, 5);
					if (fits) {
						spot  = Tile_coord(static_cast<int>(tx), static_cast<int>(ty), rest);
						reach = Fast_pathfinder_client::is_grabable(av, spot);
					}
				}
				if (!fits || !reach) {
					return std::string("{\"ok\":false,\"error\":\"")
						   + (fits ? "that spot is out of reach - stand closer" : "something is in the way there") + "\"}";
				}
			}
			const std::string nm = found->get_name();
			Game_object_shared keep;
			// Some of a pile (coins for a bet): split it, as the slider does.
			long some = 0;
			if (type == "drop" && get_int(action_json, "count", some) && some > 0) {
				const int have = found->get_quantity();
				if (some > have) {
					return "{\"ok\":false,\"error\":\"there are only " + std::to_string(have) + " in that pile\"}";
				}
				if (some < have) {
					Game_object_shared part
							= gwin->get_map()->create_ireg_object(found->get_shapenum(), found->get_framenum());
					part->set_flag(Obj_flags::okay_to_take);
					part->modify_quantity(static_cast<int>(some) - 1);    // Also picks its look.
					const std::string pnm = part->get_name();
					part->set_invalid();
					part->move(spot.tx, spot.ty, spot.tz);
					found->modify_quantity(-static_cast<int>(some));
					gwin->get_map()
							->get_chunk(spot.tx / c_tiles_per_chunk, spot.ty / c_tiles_per_chunk)
							->activate_eggs(part.get(), spot.tx, spot.ty, spot.tz, spot.tx, spot.ty);
					return "{\"ok\":true,\"did\":\"drop\",\"item\":\"" + json_escape(pnm) + "\"," + json_int("tx", spot.tx) + ','
						   + json_int("ty", spot.ty) + "}";
				}
			}
			found->remove_this(&keep);   // detach (also un-readies if worn)
			if (type == "unequip") {
				// Put it back into the pack rather than the ground.
				if (stow(holder, found)) {
					return "{\"ok\":true,\"did\":\"unequip\",\"item\":\"" + json_escape(nm) + "\""
						   + (holder != av && !holder->get_readied(backpack)
									  ? ",\"note\":\"" + json_escape(person_name(holder)) + " has no pack: it is in yours\""
									  : std::string())
						   + "}";
				}
			}
			// drop (or unequip fallback if pack is full): place at feet.
			found->set_invalid();
			found->move(spot.tx, spot.ty, spot.tz);
			// Some floors watch for a thing being put on them, as they do when a
			// player drags it there.
			gwin->get_map()
					->get_chunk(spot.tx / c_tiles_per_chunk, spot.ty / c_tiles_per_chunk)
					->activate_eggs(found, spot.tx, spot.ty, spot.tz, spot.tx, spot.ty);
			return "{\"ok\":true,\"did\":\"drop\",\"item\":\"" + json_escape(nm) + "\"," + json_int("tx", spot.tx) + ','
				   + json_int("ty", spot.ty) + "}";
		}

		if (type == "goto") {
			// Pathfind (A*) to a destination: an explicit tile {tx,ty}, or the
			// nearest NPC/object matching {name}.  Routes around walls and
			// through doorways automatically.
			// Bound the A* work so a far/unreachable goto can't stall the frame
			// loop (reset automatically when this branch returns).
			Bounded_pathfind_guard bounded_guard;
			close_windows(gwin);
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			if (our_ship(gwin)) {
				return "{\"ok\":false,\"error\":\"you are under sail: 'sail' steers the ship; to walk, 'use' the "
					   "sails to furl them first\"}";
			}
			const Tile_coord at = av->get_tile();
			long wade = 0;
			get_int(action_json, "wade", wade);
			g_may_wade = wade != 0 || poisons_at(av, at);
			long tread = 0;
			get_int(action_json, "tread", tread);
			g_may_tread = tread != 0 || harm_at(at);
			long tx = -1;
			long ty = -1;
			Tile_coord dest(0, 0, at.tz);
			bool have_dest = false;
			bool tz_was_explicit = false;
			bool to_person = false;    // a person stands ON dest: go beside them
			if (get_int(action_json, "tx", tx) && get_int(action_json, "ty", ty)) {
				// Accept an explicit target elevation (tz) if given, so the LLM
				// can disambiguate levels (ground vs wall-top vs underground).
				long tz_in = at.tz;
				tz_was_explicit = get_int(action_json, "tz", tz_in);
				dest      = Tile_coord(static_cast<int>(tx), static_cast<int>(ty),
									   static_cast<int>(tz_in));
				have_dest = true;
			} else {
				string want;
				if (get_string(action_json, "name", want)) {
					std::string wlow = want;
					std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
					// Search NPCs first, then objects.
					int best_d = 1 << 30;
					std::vector<Actor*> npcs;
					gwin->get_nearby_npcs(npcs);
					for (Actor* npc : npcs) {
						if (!npc || npc == av) {
							continue;
						}
						std::string nlow = person_name(npc);
						std::transform(nlow.begin(), nlow.end(), nlow.begin(), ::tolower);
						if (nlow.find(wlow) == std::string::npos) {
							continue;
						}
						const Tile_coord nt = npc->get_tile();
						const int d = std::abs(nt.tx - at.tx) + std::abs(nt.ty - at.ty);
						if (best_d < 0 || d < best_d) {
							best_d = d;
							dest = nt;
							have_dest = true;
							to_person = true;
						}
					}
					if (!have_dest) {
						Game_object_vector objs;
						Game_object::find_nearby(objs, at, -1, 18, 128);
						for (Game_object* obj : objs) {
							if (!obj || obj->as_actor() || obj->get_name().empty()) {
								continue;
							}
							if (lower(obj->get_name()).find(wlow) == std::string::npos
								&& lower(agent_obj_name(obj)).find(wlow) == std::string::npos) {
								continue;
							}
							const Tile_coord ot = obj->get_tile();
							const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
							if (best_d < 0 || d < best_d) {
								best_d = d;
								dest = ot;
								have_dest = true;
							}
						}
					}
				}
			}
			if (!have_dest) {
				return "{\"ok\":false,\"error\":\"can't goto that - it is not "
					   "visible and not on your map, so there's no destination. "
					   "Do NOT repeat this goto. Instead: goto a target you can "
					   "SEE (in nearby/objects) or a place in known_places by name; "
					   "give explicit {tx,ty}; or 'move'/explore in a direction to "
					   "DISCOVER it first, then goto once it's known.\"}";
			}
			// ALREADY THERE: if the avatar is already ON or ADJACENT to the
			// destination tile (Chebyshev distance <= 1), we have ARRIVED - do
			// not path (which would oscillate one tile back and forth around a
			// reached target, returning 'partial' forever and looking like a
			// loop). Report arrival so the model's "reach X" sub-goal resolves
			// and it moves on to interacting (open/take/talk/use).
			{
				const int adx = std::abs(dest.tx - at.tx);
				const int ady = std::abs(dest.ty - at.ty);
				if (std::max(adx, ady) <= 1) {
					return "{\"ok\":true,\"did\":\"goto\",\"arrived\":true,"
						   + json_int("tx", at.tx) + "," + json_int("ty", at.ty)
						   + ",\"note\":\"you are here, right next to the target - "
						     "you have arrived. A sign, book, scroll or plaque: "
						     "'read' it. Otherwise 'look' to learn about it, or "
						     "open/take/talk/use as appropriate.\"}";
				}
			}
			// Z-LAYER RESOLUTION: only when the caller did NOT give an explicit
			// tz. goto defaults the destination to the avatar's current Z; a
			// stairs/wall-top tile is only walkable at a higher Z, so targeting
			// it at ground Z paths to "under the stairs". If the dest tile is
			// blocked at the current Z but a standable surface exists higher up,
			// retarget to that Z so the pathfinder climbs. (If the LLM gave an
			// explicit tz we TRUST it and skip this heuristic.)
			// A person's own tile is blocked by the person, so the probe below
			// climbed onto whatever was above: "goto Taylor" left the Avatar on
			// the library table at height 6, where talk said Taylor was out of
			// sight. Their height is right as it is; walk up beside them.
			if (!tz_was_explicit && !to_person) {
				Game_map* gmap = gwin->get_map();
				Map_chunk* dchunk = gmap ? gmap->get_chunk(
						dest.tx / c_tiles_per_chunk, dest.ty / c_tiles_per_chunk) : nullptr;
				if (dchunk) {
					dchunk->setup_cache();
					const int lx = dest.tx % c_tiles_per_chunk;
					const int ly = dest.ty % c_tiles_per_chunk;
					int new_lift = dest.tz;
					const bool blk = dchunk->is_blocked(
							2, dest.tz, lx, ly, new_lift, av->get_type_flags(),
							1 /*max_drop*/, 6 /*max_rise: allow climbing stairs*/);
					if (blk) {
						// Blocked at this Z; probe upward for a standable surface.
						for (int z = dest.tz + 1; z <= dest.tz + 6; ++z) {
							int nl = z;
							if (!dchunk->is_blocked(2, z, lx, ly, nl,
									av->get_type_flags(), 1, 0)) {
								dest.tz = z;
								break;
							}
						}
					} else if (new_lift != dest.tz) {
						dest.tz = new_lift;   // stepping up onto a surface
					}
				}
			}
			long speed = 200;
			get_int(action_json, "speed", speed);
			if (agent_walk_to(av, dest, static_cast<int>(speed), 0, to_person ? 1 : 0)) {
				return "{\"ok\":true,\"did\":\"goto\"," + json_int("tx", dest.tx) + ","
					   + json_int("ty", dest.ty) + "}";
			}
			// DESCEND RETRY (Option B): if the same-Z path failed and we're
			// standing ELEVATED (on a wall-top/roof, at.tz > 0) with no explicit
			// tz requested, the target is very likely a GROUND tile we couldn't
			// reach because the search stayed at our high Z. Retry once at tz 0
			// so the pathfinder routes down the stairs to the ground. This is
			// self-correcting: it only kicks in AFTER the normal path fails, so
			// walking along an elevated walkway (same-Z path succeeds) is
			// unaffected. Replaces the old descend-escape band-aid.
			if (!tz_was_explicit && at.tz > 0 && dest.tz != 0) {
				Tile_coord ground_dest(dest.tx, dest.ty, 0);
				if (agent_walk_to(av, ground_dest, static_cast<int>(speed))) {
					return "{\"ok\":true,\"did\":\"goto\",\"descended\":true,"
						   + json_int("tx", ground_dest.tx) + ","
						   + json_int("ty", ground_dest.ty) + "}";
				}
			}
			// Path failed - a closed door may be blocking. Open the nearest
			// closed door and retry once (the pathfinder also auto-opens doors
			// it walks into, but only if it found a path in the first place).
			{
				Game_object_vector nd;
				Game_object::find_nearby(nd, at, -1, 6, 128);
				Game_object* door = nullptr;
				int          bd   = 1 << 30;
				for (Game_object* obj : nd) {
					if (!obj || !obj->get_info().is_door()) {
						continue;
					}
					if ((obj->get_framenum() % 4) >= 2) {
						continue;    // already open
					}
					const Tile_coord ot = obj->get_tile();
					const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
					if (d < bd) {
						bd = d;
						door = obj;
					}
				}
				if (door) {
					door->activate();    // open it
					if (agent_walk_to(av, dest, static_cast<int>(speed))) {
						return "{\"ok\":true,\"did\":\"goto\",\"opened_door\":true,"
							   + json_int("tx", dest.tx) + "," + json_int("ty", dest.ty) + "}";
					}
				}
			}
			// Is it only caltrops or fire in the way? Say so before walking up to
			// them: the party once went straight over some that lay wall to wall.
			if (!g_may_tread) {
				const long left   = g_pathfind_budget;
				g_may_tread       = true;
				g_pathfind_budget = 30000;
				const bool over   = agent_walk_to(av, dest, static_cast<int>(speed));
				g_may_tread       = false;
				g_pathfind_budget = left;
				if (over) {
					av->stop();
					av->set_action(nullptr);
					Egg_object* f  = nullptr;
					Tile_coord  ft = at;
					for (int d = 1; d <= 40 && !f; ++d) {
						for (int y = -d; y <= d && !f; ++y) {
							for (int x = -d; x <= d && !f; x += std::abs(y) == d ? 1 : 2 * d) {
								ft = Tile_coord((at.tx + x + c_num_tiles) % c_num_tiles, (at.ty + y + c_num_tiles) % c_num_tiles, at.tz);
								f  = harm_at(ft);
							}
						}
					}
					std::string what = f ? lower_name(f) : std::string();
					if (what.empty()) {
						what = "something harmful on the ground";
					}
					return "{\"ok\":false,\"harm\":true,\"error\":\"the only way found there leads over " + json_escape(what)
						   + (f ? ", nearest at (" + std::to_string(ft.tx) + "," + std::to_string(ft.ty) + ")" : std::string())
						   + ", which hurts everyone who steps there. "
						   + (f && f->is_dragable() ? "Stand beside them and 'take' them up to clear a way, go" : "Go")
						   + " round by another way, or add \\\"tread\\\":true to walk over it all the same.\"}";
				}
			}
			// Pathfinder gave up on the exact destination (too far / walls in
			// the way). A human sees the 2D map and walks to the nearest
			// reachable spot toward the target, then continues. Emulate that:
			// try A* to intermediate tiles along the line to the target,
			// progressively closer to us, and go to the first REACHABLE one.
			{
				const int dx = dest.tx - at.tx;
				const int dy = dest.ty - at.ty;
				const int dist = std::max(std::abs(dx), std::abs(dy));
				// Try waypoints at ~90%, 75%, 60%, ... of the way, plus small
				// lateral offsets, so we route around an obstacle rather than
				// give up. First reachable waypoint wins.
				static const double fracs[] = {0.85, 0.7, 0.55, 0.4, 0.25, 0.15};
				for (double f : fracs) {
					const int wx = at.tx + static_cast<int>(dx * f);
					const int wy = at.ty + static_cast<int>(dy * f);
					// Try the point and a few lateral nudges (to slip around
					// a wall corner).
					const int off[][2] = {{0, 0}, {2, 0}, {-2, 0}, {0, 2},
										  {0, -2}, {3, 3}, {-3, 3}, {3, -3}, {-3, -3}};
					for (auto& o : off) {
						Tile_coord wp(
								(wx + o[0] + c_num_tiles) % c_num_tiles,
								(wy + o[1] + c_num_tiles) % c_num_tiles, at.tz);
						if (wp.tx == at.tx && wp.ty == at.ty) {
							continue;
						}
						// Our pick, not his: never stop him in a swamp.
						if (poisons_at(av, wp)) {
							continue;
						}
						if (agent_walk_to(av, wp, static_cast<int>(speed))) {
							if (std::max(std::abs(wp.tx - dest.tx), std::abs(wp.ty - dest.ty)) <= 1) {
								// The target tile itself is blocked (a sign
								// post, a table) and we are walking to the
								// tile beside it: that IS arriving.
								return "{\"ok\":true,\"did\":\"goto\",\"arrived\":true,"
									   + json_int("tx", wp.tx) + "," + json_int("ty", wp.ty)
									   + ",\"note\":\"walking right up to the target "
									     "(you will stand next to it). A sign, book or "
									     "scroll: 'read' it. Otherwise 'look', or "
									     "open/take/talk/use as appropriate.\"}";
							}
							return "{\"ok\":true,\"did\":\"goto\",\"partial\":true,"
								   + json_int("tx", wp.tx) + "," + json_int("ty", wp.ty)
								   + "," + json_int("toward_tx", dest.tx) + ","
								   + json_int("toward_ty", dest.ty) + "}";
						}
					}
					(void)dist;
				}
			}
			// Last resort: a single walk-step toward the target if the adjacent
			// tile is free (handles the very-close case).
			{
				Game_map* gmap = gwin->get_map();
				const int ddx  = (dest.tx > at.tx) - (dest.tx < at.tx);
				const int ddy  = (dest.ty > at.ty) - (dest.ty < at.ty);
				// Only for a target that's really close. For a far one, a
				// single blind step said "ok" and went nowhere useful (once
				// onto a forge's firepit).
				const int dist = std::max(std::abs(dest.tx - at.tx), std::abs(dest.ty - at.ty));
				if ((ddx || ddy) && gmap && dist <= 6) {
					const Tile_coord step(
							(at.tx + ddx + c_num_tiles) % c_num_tiles,
							(at.ty + ddy + c_num_tiles) % c_num_tiles, at.tz);
					// One step and no more, and not off the bank into a swamp:
					// a mouse walk went on for several tiles, and with the
					// Avatar in the swamp the whole party waded in after.
					if (!gmap->is_tile_occupied(step) && (g_may_wade || !poisons_at(av, step)) && (g_may_tread || !harm_at(step))) {
						av->walk_to_tile(step, static_cast<int>(speed), 0);
						return "{\"ok\":true,\"did\":\"goto\",\"stepped\":true,"
							   + json_int("tx", dest.tx) + "," + json_int("ty", dest.ty) + "}";
					}
				}
			}
			// Is it only a swamp that is in the way?
			if (!g_may_wade) {
				g_may_wade        = true;
				g_pathfind_budget = 30000;
				const bool wet    = agent_walk_to(av, dest, static_cast<int>(speed));
				g_may_wade        = false;
				if (wet) {
					av->stop();
					av->set_action(nullptr);
					return "{\"ok\":false,\"swamp\":true,\"error\":\"the only way found there leads through a "
						   "SWAMP, which poisons all of you. Go round it by another way, or add "
						   "\\\"wade\\\":true to walk through it all the same.\"}";
				}
			}
			// Say so if it is the tile itself that nobody can stand on (rock,
			// wall, water): that is a different problem from a blocked way.
			{
				Map_chunk* const dchunk = gwin->get_map()->get_chunk(
						dest.tx / c_tiles_per_chunk, dest.ty / c_tiles_per_chunk);
				int nl = dest.tz;
				dchunk->setup_cache();
				if (dchunk->is_blocked(
							2, dest.tz, dest.tx % c_tiles_per_chunk, dest.ty % c_tiles_per_chunk,
							nl, av->get_type_flags(), 1, 6)) {
					return "{\"ok\":false,\"error\":\"no path to destination - nobody can stand "
						   "on (" + std::to_string(dest.tx) + "," + std::to_string(dest.ty)
						   + "): it is rock, wall, water or the like, and no way was found "
						     "to a spot near it.\"}";
				}
			}
			return "{\"ok\":false,\"error\":\"no path to destination - it may be "
				   "too far to plan in one go, or walled off. Try a nearer point on the way "
				   "(or explore), or look for a door.\"}";
		}

		if (type == "open") {
			// OPEN a specific door, container, or body. Targeting:
			//   {"name":"chest"}  - nearest object whose name contains this
			//   {"tx":X,"ty":Y} or {"dx":,"dy":} - object at/near that tile
			//   (none)            - nearest door (back-compat)
			// A door toggles open/closed. A container/body is opened so its
			// CONTENTS become visible (reported below) - it does NOT auto-take
			// anything; use "take <item>" or "loot" for that.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			const Tile_coord   at = av->get_tile();
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			long wtx = -1, wty = -1;
			bool have_xy = get_int(action_json, "tx", wtx) && get_int(action_json, "ty", wty);
			if (!have_xy) {
				long dx = 0, dy = 0;
				if (get_int(action_json, "dx", dx) && get_int(action_json, "dy", dy)) {
					wtx = at.tx + dx; wty = at.ty + dy; have_xy = true;
				}
			}
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, 4, 128);
			Game_object* best   = nullptr;
			int          best_d = 1 << 30;
			for (Game_object* obj : objs) {
				if (!obj) {
					continue;
				}
				const Shape_info& info = obj->get_info();
				const bool is_door = info.is_door();
				const bool is_cont = info.get_shape_class() == Shape_info::container;
				const bool is_body = info.is_body_shape();
				Actor* act = obj->as_actor();
				const bool is_dead = act && act->is_dead();
				if (!is_door && !is_cont && !is_body && !is_dead) {
					continue;
				}
				const Tile_coord ot = obj->get_tile();
				// Filter by the requested target, if any.
				if (!wlow.empty()) {
					std::string nlow = obj->get_name();
					std::transform(nlow.begin(), nlow.end(), nlow.begin(), ::tolower);
					// Or as the state calls it: "fighter body".
					std::string slow = agent_obj_name(obj);
					std::transform(slow.begin(), slow.end(), slow.begin(), ::tolower);
					if (nlow.find(wlow) == std::string::npos && slow.find(wlow) == std::string::npos) {
						continue;
					}
				}
				if (have_xy && (std::abs(ot.tx - (int)wtx) + std::abs(ot.ty - (int)wty) > 2)) {
					continue;
				}
				const int d = 2 * (std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty)) + (is_door ? 0 : holds_nothing(obj));
				if (best_d < 0 || d < best_d) {
					best_d = d;
					best   = obj;
				}
			}
			// If no name/xy given and nothing matched, fall back to nearest door.
			if (!best && wlow.empty() && !have_xy) {
				for (Game_object* obj : objs) {
					if (!obj || !obj->get_info().is_door()) {
						continue;
					}
					const Tile_coord ot = obj->get_tile();
					const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
					if (best_d < 0 || d < best_d) { best_d = d; best = obj; }
				}
			}
			if (!best) {
				return "{\"ok\":false,\"error\":\"nothing to open there (name a "
					   "visible container/body/door, or give tx,ty)\"}";
			}
			const std::string onm = best->get_name();
			const bool is_door_t = best->get_info().is_door();
			const int  frame0    = best->get_framenum();
			if (!is_door_t && best->as_container()) {
				std::string olow = onm;
				std::transform(olow.begin(), olow.end(), olow.begin(), ::tolower);
				if (olow.find("locked") != std::string::npos) {
					// Locked chests are their own shape ("locked chest").
					// We used to list the contents anyway, so a lock meant
					// nothing to the agent.
					return "{\"ok\":false,\"error\":\"the " + json_escape(onm)
						   + " is LOCKED. Try 'unlock' (uses a key you carry) or a "
						     "lockpick on it.\",\"locked\":true}";
				}
			}
			if (is_door_t) {
				// "open" on a door that is already open used to CLOSE it
				// (activate() toggles) and still report "opened" - the agent
				// shut itself in. Same passability test as the "doors" list.
				if (!door_is_closed(best)) {
					return "{\"ok\":true,\"did\":\"open\",\"target\":\""
						   + json_escape(onm) + "\",\"kind\":\"door\","
						     "\"already_open\":true,\"note\":\"this door is "
						     "ALREADY OPEN - nothing changed. Walk through it "
						     "(goto a tile on the other side).\"}";
				}
			}
			best->activate();    // toggles a door; opens a container/body
			if (is_door_t && best->get_framenum() == frame0) {
				// Nothing changed: the door is locked. Reporting "did open"
				// here sent the model back to the same door for dozens of
				// turns. Say so, and how to get through.
				if (frame0 % 4 == 3) {
					return "{\"ok\":false,\"error\":\"the " + json_escape(onm)
						   + " didn't open - a green sign glows on it: it is "
							 "held by a MAGIC lock, not one for keys or picks.\",\"locked\":true}";
				}
				return "{\"ok\":false,\"error\":\"the " + json_escape(onm)
					   + " didn't open - it's LOCKED. Try 'unlock' (uses a key "
					     "you carry) or use a lockpick on it ({\\\"type\\\":\\\"use\\\","
					     "\\\"name\\\":\\\"lockpick\\\",\\\"on\\\":\\\"door\\\"}), or find "
					     "another way in or out.\",\"locked\":true}";
			}
			if (is_door_t) {
				return "{\"ok\":true,\"did\":\"open\",\"target\":\""
					   + json_escape(onm) + "\",\"kind\":\"door\"}";
			}
			// Report the container's/body's CONTENTS (no auto-take). The agent
			// then chooses to "take <item>" or "loot".
			std::string items;
			int n = 0;
			std::vector<std::pair<std::string, int>> kinds;
			if (Container_game_object* cont = best->as_container()) {
				Game_object*    it;
				Object_iterator next(cont->get_objects());
				while ((it = next.get_next()) != nullptr) {
					// Same things counted together, in the order found: the
					// ship's hold has 35 things of a dozen kinds.
					const std::string name = told_with_contents(it);
					const auto same = std::find_if(kinds.begin(), kinds.end(), [&name](const auto& k) {
						return k.first == name;
					});
					if (same != kinds.end()) {
						++same->second;
					} else {
						kinds.emplace_back(name, 1);
					}
					++n;
				}
			}
			for (size_t i = 0; i < kinds.size() && i < 30; ++i) {
				items += (i ? ",\"" : "\"") + json_escape(kinds[i].first)
						 + (kinds[i].second > 1 ? " x" + std::to_string(kinds[i].second) : "") + "\"";
			}
			return "{\"ok\":true,\"did\":\"open\",\"target\":\"" + json_escape(onm)
				   + "\",\"kind\":\"container\",\"contents\":[" + items
				   + "],\"count\":" + std::to_string(n)
				   + (n == 0 ? ",\"empty\":true" : "") + "}";
		}

		if (type == "cast") {
			// Cast a spell from the book you carry, aimed beforehand at a
			// person or thing ("on") or a spot (on_tx, on_ty).
			Actor* av = gwin->get_main_actor();
			Spellbook_object* book = av && GAME_BG ? carried_spellbook(av) : nullptr;
			if (!book) {
				return "{\"ok\":false,\"error\":\"you carry no spellbook\"}";
			}
			string want;
			if (!get_string(action_json, "spell", want) || want.empty()) {
				get_string(action_json, "name", want);
			}
			int spell = -1;
			for (int sp = 0; sp < 72; sp++) {
				if (lower(spell_names[sp].name) == lower(want)) {
					spell = sp;
				}
			}
			if (spell < 0 || !book->has_spell(spell)) {
				return "{\"ok\":false,\"error\":\"your spellbook has no spell called '" + json_escape(want) + "'\"}";
			}
			const std::string cannot = why_not_cast(av, book, spell);
			if (!cannot.empty()) {
				return "{\"ok\":false,\"error\":\"cannot cast " + std::string(spell_names[spell].name) + ": "
					   + json_escape(cannot) + "\"}";
			}
			const Tile_coord at = av->get_tile();
			Game_object*     aim = av;
			std::string      aim_name = "yourself";
			long             on_tx = -1;
			long             on_ty = -1;
			Tile_coord       spot(0, 0, 0);
			const bool       tile = get_int(action_json, "on_tx", on_tx) && get_int(action_json, "on_ty", on_ty);
			string           on;
			// With a name as well, the tile says which one of several is meant.
			const bool       named   = get_string(action_json, "on", on) && !on.empty();
			const bool       at_spot = tile && !named;
			if (at_spot) {
				spot = Tile_coord(static_cast<int>(on_tx), static_cast<int>(on_ty), at.tz);
				spot.fixme();
				if (spot.distance_2d(at) > 28) {
					return "{\"ok\":false,\"error\":\"that spot is " + std::to_string(spot.distance_2d(at))
						   + " tiles off: you can aim 28 tiles far at most\"}";
				}
				aim_name = "(" + std::to_string(on_tx) + "," + std::to_string(on_ty) + ")";
			} else if (named) {
				const std::string olow = lower(on);
				if (olow != "me" && olow != "myself" && olow != "self" && olow != "avatar") {
					// Nearest person, beast or thing on screen by that name;
					// people and beasts first.
					Game_object_vector near_objs;
					Game_object::find_nearby(near_objs, at, -1, 28, 128);
					aim       = nullptr;
					int nd    = 1 << 30;
					for (Game_object* o : near_objs) {
						if (!o || o == av) {
							continue;
						}
						Actor*            who = o->as_actor();
						const std::string l   = lower(who ? person_name(who) : o->get_name());
						if (l.empty() || l.find(olow) == std::string::npos || (who && who->is_dead())) {
							continue;
						}
						const Tile_coord ot = o->get_tile();
						const int        d  = tile ? std::max(std::abs(ot.tx - static_cast<int>(on_tx)),
															  std::abs(ot.ty - static_cast<int>(on_ty)))
												   : ot.distance_2d(at) + (who ? 0 : 1000);
						if (d < nd && (!tile || d <= 2)) {
							nd  = d;
							aim = o;
							aim_name = who ? person_name(who)
									   : o->get_name() + " at (" + std::to_string(ot.tx) + "," + std::to_string(ot.ty) + ")";
						}
					}
					if (!aim) {
						return "{\"ok\":false,\"error\":\"nobody and nothing called '" + json_escape(on)
							   + "' within 28 tiles of you, as far as you can aim\"}";
					}
				}
			} else if (spell_names[spell].aimed) {
				return "{\"ok\":false,\"error\":\"" + std::string(spell_names[spell].name)
					   + " must be aimed: say on whom or what (on), or where (on_tx, on_ty)\"}";
			}
			// Strike an enemy with a spell and it is a fight, as with "attack":
			// otherwise the companions stand by and watch (seen live).
			bool   joined = false;
			Actor* foe    = !at_spot && aim != av && aim ? aim->as_actor() : nullptr;
			if (spell_names[spell].aimed && foe && !foe->is_in_party()
				&& (foe->get_effective_alignment() == Actor::evil
					|| foe->get_effective_alignment() == Actor::chaotic
					|| (foe->get_target() && foe->get_target()->as_actor()
						&& (foe->get_target() == av || foe->get_target()->as_actor()->is_in_party())))) {
				av->set_target(foe);
				if (!gwin->in_combat()) {
					ActionCombat(nullptr);
					joined = true;
				}
			}
			const int mana0 = av->get_property(Actor::mana);
			book->do_spell(av, spell, true, false, at_spot ? nullptr : aim, at_spot ? &spot : nullptr);
			return "{\"ok\":true,\"did\":\"cast\"," + json_str("spell", spell_names[spell].name) + ","
				   + (spell_names[spell].aimed ? json_str("on", aim_name) + "," : std::string())
				   + json_int("mana_used", mana0 - av->get_property(Actor::mana)) + ","
				   + json_int("mana_left", av->get_property(Actor::mana)) + ","
				   + json_bool("combat_mode_on", joined) + "}";
		}

		// Steering a ship (carpet, cart): "sea_route" plans, "sail_leg" goes
		// straight for a spot. The driver's "sail" puts the two together.
		if (type == "sea_route" || type == "sail_leg" || type == "berth") {
			Barge_object* ship = our_ship(gwin);
			long          tx   = -1;
			long          ty   = -1;
			if (!ship) {
				return "{\"ok\":false,\"error\":\"you are not under sail: go aboard a ship that is yours, "
					   "then 'use' its sails\"}";
			}
			if (!get_int(action_json, "tx", tx) || !get_int(action_json, "ty", ty) || tx < 0 || ty < 0
				|| tx >= c_num_tiles || ty >= c_num_tiles) {
				return "{\"ok\":false,\"error\":\"say where to: tx, ty\"}";
			}
			const Tile_coord at = ship->get_center();
			if (type == "sail_leg") {
				// Twice: turning moves the spot she is steered by, so the first
				// may only turn her and the second sets the true course.
				for (int i = 0; i < 2; ++i) {
					const Tile_coord b = ship->get_tile();
					const Tile_coord c = ship->get_center();
					ship->travel_to_tile(
							Tile_coord(static_cast<int>(tx) + b.tx - c.tx, static_cast<int>(ty) + b.ty - c.ty, b.tz), 80);
				}
				return "{\"ok\":true,\"did\":\"sail_leg\"}";
			}
			if (type == "berth") {
				Berth b;
				if (!find_berth(ship, Tile_coord(static_cast<int>(tx), static_cast<int>(ty), 0), b)) {
					return "{\"ok\":false,\"error\":\"no shore or dock within 96 tiles of there where the ship can "
						   "lie alongside\"}";
				}
				std::ostringstream out;
				out << "{\"ok\":true,\"did\":\"berth\",\"from\":[" << b.from.tx << ',' << b.from.ty << "],\"at\":["
					<< b.at.tx << ',' << b.at.ty << "],\"ashore\":[" << b.ashore.tx << ',' << b.ashore.ty << "]}";
				return out.str();
			}
			std::set<std::pair<int, int>> avoid;    // "x,y;x,y": tiles
			string                        av_txt;
			get_string(action_json, "avoid", av_txt);
			std::istringstream in(av_txt);
			int                x;
			int                y;
			char               c;
			while (in >> x >> c >> y) {
				avoid.insert({x / sea_cell, y / sea_cell});
				in >> c;
			}
			int                off = 0;
			const auto         way = sea_route(at, Tile_coord(static_cast<int>(tx), static_cast<int>(ty), 0), avoid, off);
			std::ostringstream out;
			out << "{\"ok\":true,\"did\":\"sea_route\"," << json_int("off", off) << ",\"route\":[";
			for (size_t i = 0; i < way.size(); ++i) {
				out << (i ? "," : "") << '[' << way[i].first << ',' << way[i].second << ']';
			}
			out << "]}";
			return out.str();
		}

		if (type == "search_walls") {
			// What a player does to find a hidden door: click along the walls
			// close by. Walls are never listed, so nothing is said of them
			// until someone stands there and tries.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			const Tile_coord   at = av->get_tile();
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, 5, 128);
			std::vector<std::pair<int, Game_object_shared>> walls;
			for (Game_object* obj : objs) {
				if (!obj || obj->as_actor()) {
					continue;
				}
				// The rock of a cave hides doors as well as any wall.
				const std::string stuff = lower(obj->get_name());
				// So does a door that is not called one.
				const bool posing = obj->get_info().is_door() && stuff.find("door") == std::string::npos
									&& stuff.find("gate") == std::string::npos && stuff.find("portcullis") == std::string::npos;
				if (!posing && stuff.find("wall") == std::string::npos && stuff.find("cavern") == std::string::npos
					&& stuff.find("mountain") == std::string::npos) {
					continue;
				}
				const Tile_coord ot = obj->get_tile();
				if (std::abs(ot.tz - at.tz) > 4
					|| !(obj->usecode_exists() || obj->get_info().is_door())) {
					continue;
				}
				walls.emplace_back(
						std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty),
						obj->shared_from_this());
			}
			std::sort(walls.begin(), walls.end(), [](const auto& a, const auto& b) {
				return a.first < b.first;
			});
			std::string tried;
			for (auto& w : walls) {
				// Many a wall answers a click; a hidden door is one that moves.
				Game_object*     wall  = w.second.get();
				const Tile_coord wt    = wall->get_tile();
				const int        shape = wall->get_shapenum();
				const int        frame = wall->get_framenum();
				wall->activate();
				const bool moved = wall->get_shapenum() != shape
								   || wall->get_framenum() != frame
								   || wall->is_pos_invalid() || !(wall->get_tile() == wt);
				std::cerr << "search_walls: " << shape << ':' << frame << " q"
						  << wall->get_quality() << " door " << wall->get_info().is_door()
						  << " at " << wt.tx << ',' << wt.ty << " moved " << moved
						  << std::endl;
				tried += (tried.empty() ? "" : " ") + std::to_string(shape) + ':' + std::to_string(frame) + '@'
						 + std::to_string(wt.tx) + ',' + std::to_string(wt.ty);
				if (moved) {
					return "{\"ok\":true,\"did\":\"search_walls\",\"found\":true,\"tx\":"
						   + std::to_string(wt.tx) + ",\"ty\":" + std::to_string(wt.ty)
						   + ",\"note\":\"the wall at (" + std::to_string(wt.tx) + ","
						   + std::to_string(wt.ty) + ") is a hidden door; it moved when you "
						   "pushed it\"}";
				}
			}
			return "{\"ok\":true,\"did\":\"search_walls\",\"found\":false,\"note\":"
				   "\"pushed the walls within 5 tiles: nothing moved\"," + json_str("log_only", tried) + "}";
		}

		if (type == "unlock" || type == "use_key") {
			// Try the party's KEYS on the nearest locked door/container (the
			// headless equivalent of Exult's 'Try keys'). Finds the nearest
			// locked object within reach, reads its lock quality, looks for a
			// matching key (shape 641) in the party, and uses it. A human does
			// this by using a key on the lock.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			const Tile_coord at = av->get_tile();
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, 3, 128);
			// What lies in a body or an open container too: a troll's locked chest.
			std::vector<std::pair<Game_object*, Tile_coord>> all;
			for (Game_object* obj : objs) {
				if (obj && !obj->as_actor()) {
					all.emplace_back(obj, obj->get_tile());
				}
			}
			for (size_t i = 0; i < all.size(); ++i) {
				Container_game_object* const c = all[i].first->as_container();
				if (!c || c->get_info().is_container_locked()) {
					continue;
				}
				const Tile_coord where = all[i].second;
				Object_iterator  it(c->get_objects());
				while (Game_object* const inner = it.get_next()) {
					all.emplace_back(inner, where);
				}
			}
			string want;
			get_string(action_json, "name", want);
			std::transform(want.begin(), want.end(), want.begin(), ::tolower);
			Game_object* locked = nullptr;
			int          best_d = 1 << 30;
			for (const auto& [obj, ot] : all) {
				const Shape_info& info = obj->get_info();
				// Target the nearest DOOR or CONTAINER (like Exult's Try-Keys,
				// which doesn't pre-check locked-ness - it just tries the keys;
				// a non-locked or non-matching target simply won't unlock).
				const bool is_door = info.is_door();
				const bool is_cont = info.get_shape_class() == Shape_info::container;
				if (!is_door && !is_cont) {
					continue;
				}
				if (!want.empty() && lower_name(obj).find(want) == std::string::npos) {
					continue;
				}
				// The one asked for, if a tile was given, else the nearest.
				long want_tx = at.tx, want_ty = at.ty;
				get_int(action_json, "tx", want_tx);
				get_int(action_json, "ty", want_ty);
				const int d = std::abs(ot.tx - static_cast<int>(want_tx))
							  + std::abs(ot.ty - static_cast<int>(want_ty))
							  // An open box or a body is the last thing one tries a key on.
							  + (is_cont && !info.is_container_locked() ? 1000 : 0);
				if (d < best_d) {
					best_d = d;
					locked = obj;
				}
			}
			if (!locked) {
				return "{\"ok\":false,\"error\":\"no locked door or container "
					   "within reach - stand right next to the locked thing\"}";
			}
			const int qual = locked->get_quality();    // key quality must match
			Actor*    party[10];
			const int party_cnt = gwin->get_party(&party[0], 1);
			for (int i = 0; i < party_cnt; i++) {
				Game_object_vector keys;
				if (party[i]->get_objects(keys, 641, qual, c_any_framenum)) {
					for (auto* k : keys) {
						if (k->inside_locked()) {
							continue;
						}
						Usecode_machine* uc = gwin->get_usecode();
						Game_object*     oldtarg;
						Tile_coord*      oldtile;
						uc->save_intercept(oldtarg, oldtile);
						uc->intercept_click_on_item(locked);
						k->activate();
						uc->restore_intercept(oldtarg, oldtile);
						return "{\"ok\":true,\"did\":\"unlock\",\"note\":\"used a "
							   "matching key on the lock\"}";
					}
				}
			}
			Game_object* const outer = locked->get_outermost();
			const Tile_coord   lt    = outer ? outer->get_tile() : locked->get_tile();
			return "{\"ok\":false,\"error\":\"none of your keys fits the "
				   + json_escape(locked->get_name()) + " at (" + std::to_string(lt.tx) + ","
				   + std::to_string(lt.ty) + "). "
				   "Find the right key (on the ground, a body, or another "
				   "container - often near who/what it belongs to) and pick it "
				   "up, then try unlock again.\"}";
		}

		if (type == "use") {
			// GENERIC interaction = the player's double-click. In Ultima VII
			// nearly every interactive object (well, winch, lever, switch,
			// sextant, carriage, boat/ship, bed, plaque, moongate, etc.) does
			// its thing via activate()->usecode when double-clicked. One tool
			// covers them all: find the named (or nearest) object within reach
			// and activate it. params: {"name":"<object>"} to pick a specific
			// one, else the nearest non-scenery activatable object.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string want;
			get_string(action_json, "name", want);
			std::string wlow = want;
			std::transform(wlow.begin(), wlow.end(), wlow.begin(), ::tolower);
			const Tile_coord at = av->get_tile();
			Game_object_vector objs;
			Game_object::find_nearby(objs, at, -1, 4, 128);
			// The one at the tile given, where there are several: each stone of a
			// wall, say. (With "on", the tile is that of the other thing.)
			long   use_tx = at.tx;
			long   use_ty = at.ty;
			string on_what;
			if (!get_string(action_json, "on", on_what) || on_what.empty()) {
				get_int(action_json, "tx", use_tx);
				get_int(action_json, "ty", use_ty);
			}
			Game_object* best = nullptr;
			int          best_d = 1 << 30;
			for (Game_object* obj : objs) {
				if (!obj || obj->as_actor()) {
					continue;    // NPCs are 'talk'/'attack', not 'use'
				}
				const std::string nm = obj->get_name();
				if (nm.empty()) {
					continue;
				}
				if (!wlow.empty()) {
					std::string nlow = nm;
					std::transform(nlow.begin(), nlow.end(), nlow.begin(), ::tolower);
					if (nlow.find(wlow) == std::string::npos) {
						continue;
					}
				}
				const Tile_coord ot = obj->get_tile();
				const int d = std::abs(ot.tx - static_cast<int>(use_tx)) + std::abs(ot.ty - static_cast<int>(use_ty));
				if (best_d < 0 || d < best_d) {
					best_d = d;
					best = obj;
				}
			}
			if (Game_object* part = ship_part(gwin, wlow)) {
				best = part;
			}
			// If not found in the world (and a name was given), also check the
			// avatar's OWN inventory - a human double-clicks carried items too
			// (drink a potion, read a scroll, use a tool/sextant in the pack).
			// The same when the one lying here is somebody else's: we bought
			// mutton, and ate the butcher's off his counter.
			Actor*       item_owner = nullptr;    // companion carrying it, if any
			Game_object* not_ours   = nullptr;
			long         named_tx   = 0;
			if (best && !wlow.empty() && best->is_dragable() && !best->get_flag(Obj_flags::okay_to_take)
				&& !get_int(action_json, "tx", named_tx)) {
				not_ours = best;
				best     = nullptr;
			}
			if (!best && !wlow.empty()) {
				Container_game_object* pack = av->get_readied(backpack)
						? av->get_readied(backpack)->as_container()
						: nullptr;
				// Then the companions' own things (Iolo's beef, Spark's
				// grapes): the player opens their packs just as freely.
				std::vector<std::pair<Container_game_object*, Actor*>> roots;
				if (pack) {
					roots.emplace_back(pack, nullptr);
				}
				roots.emplace_back(av, nullptr);    // a bedroll on the back
				{
					Actor*    party[9];
					const int cnt = gwin->get_party(party, 0);
					for (int i = 0; i < cnt; ++i) {
						if (party[i]) {
							roots.emplace_back(party[i], party[i]);
						}
					}
				}
				for (auto& [root, owner] : roots) {
					if (best) {
						break;
					}
					std::vector<Container_game_object*> stack{root};
					while (!stack.empty() && !best) {
						Container_game_object* c = stack.back();
						stack.pop_back();
						Object_iterator it(c->get_objects());
						Game_object* inner;
						while ((inner = it.get_next()) != nullptr) {
							std::string l = inner->get_name();
							std::transform(l.begin(), l.end(), l.begin(), ::tolower);
							if (!l.empty() && l.find(wlow) != std::string::npos) {
								best       = inner;
								item_owner = owner;
								break;
							}
							if (Container_game_object* ic = inner->as_container()) {
								stack.push_back(ic);
							}
						}
					}
				}
			}
			if (!best) {
				best = not_ours;
			}
			if (!best) {
				// Report visible-but-far so the agent can walk over (like take).
				if (!wlow.empty()) {
					Game_object_vector far_objs;
					Game_object::find_nearby(far_objs, at, -1, 24, 128);
					for (Game_object* obj : far_objs) {
						if (!obj || obj->as_actor()) {
							continue;
						}
						std::string l = obj->get_name();
						std::transform(l.begin(), l.end(), l.begin(), ::tolower);
						if (!l.empty() && l.find(wlow) != std::string::npos) {
							const Tile_coord ot = obj->get_tile();
							std::ostringstream fe;
							fe << "{\"ok\":false,\"error\":\"'" << json_escape(wlow)
							   << "' is too far to use. goto tile (" << ot.tx << ","
							   << ot.ty << ") first, then use.\","
							   << json_int("target_tx", ot.tx) << ','
							   << json_int("target_ty", ot.ty) << "}";
							return fe.str();
						}
					}
				}
				return "{\"ok\":false,\"error\":\"no usable object within reach "
					   "(stand next to the well/lever/winch/etc. and try again)\"}";
			}
			const std::string nm = best->get_name();
			{
				// A map is LOOKED AT, and stays up until put away. Activating
				// it blocks until then, so reply first and unfold it after
				// (as "talk" does).
				std::string ml = nm;
				std::transform(ml.begin(), ml.end(), ml.begin(), ::tolower);
				if (ml == "map" || ml.find(" map") != std::string::npos) {
					g_llm_deferred_use = best;
					return "@USE@" + nm;
				}
			}
			// Many items then ask the player to CLICK a target (food: "who
			// eats?", potions, keys, tools). With no mouse that click never
			// comes and the engine blocks forever - every hungry "use bread"
			// timed out. Pre-answer it with Exult's own click intercept: the
			// avatar, or the person named in "on" (feed Iolo).
			// A companion's own food is eaten by that companion unless told
			// otherwise.
			Game_object* target = item_owner ? static_cast<Game_object*>(item_owner) : av;
			string on;
			if (get_string(action_json, "on", on) && !on.empty()) {
				std::string olow = on;
				std::transform(olow.begin(), olow.end(), olow.begin(), ::tolower);
				Game_object* found = (olow == "me" || olow == "myself" || olow == "self" || olow == "avatar") ? av : nullptr;
				std::vector<Actor*> people;
				if (!found) {
					gwin->get_nearby_npcs(people);
				}
				for (Actor* a : people) {
					std::string l = a ? person_name(a) : std::string();
					std::transform(l.begin(), l.end(), l.begin(), ::tolower);
					if (a && !l.empty() && l.find(olow) != std::string::npos) {
						found = a;
						break;
					}
				}
				// ...or a nearby THING: a lockpick or key used on a door or
				// chest, a bucket on a well.
				if (!found) {
					Game_object_vector nearby;
					Game_object::find_nearby(nearby, at, -1, 4, 128);
					int nd = 1 << 30;
					for (Game_object* o : nearby) {
						if (!o || o == best || o->as_actor()) {
							continue;
						}
						std::string l = o->get_name();
						std::transform(l.begin(), l.end(), l.begin(), ::tolower);
						if (l.empty() || l.find(olow) == std::string::npos) {
							continue;
						}
						const Tile_coord ot = o->get_tile();
						const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
						if (d < nd) {
							nd = d;
							found = o;
						}
					}
				}
				if (!found) {
					return "{\"ok\":false,\"error\":\"nothing called '" + json_escape(on)
						   + "' within reach to use it on - stand next to it\"}";
				}
				target = found;
			}
			Usecode_machine* ucm = gwin->get_usecode();
			// Aimed at a spot on the ground (an orb that opens a gate there, a
			// spade): answer the item's question with that tile.
			long on_tx = -1;
			long on_ty = -1;
			if (ucm && get_int(action_json, "on_tx", on_tx) && get_int(action_json, "on_ty", on_ty)) {
				Tile_coord spot(static_cast<int>(on_tx), static_cast<int>(on_ty), at.tz);
				spot.fixme();
				if (spot.distance_2d(at) > 12) {
					return "{\"ok\":false,\"error\":\"(" + std::to_string(on_tx) + ","
						   + std::to_string(on_ty) + ") is too far away to point at\"}";
				}
				ucm->intercept_click_on_item(nullptr);
				ucm->intercept_click_on_tile(new Tile_coord(spot));
				best->activate(Usecode_machine::double_click);
				const bool asked = ucm->get_intercept_click_on_tile() == nullptr;
				if (!asked) {
					ucm->intercept_click_on_tile(nullptr);    // never asked where
				}
				return "{\"ok\":true,\"did\":\"use\"," + json_str("object", nm) + ","
					   + json_int("on_tx", on_tx) + "," + json_int("on_ty", on_ty) + ","
					   + json_bool("aimed", asked) + "}";
			}
			if (ucm) {
				ucm->intercept_click_on_item(target);
			}
			// Belt and braces: some items wait for a click in their own way
			// (a lockpick hung the engine even with the intercept set). Queue a
			// real left click on the target's spot on screen; if nothing waits
			// for it, the main loop just "identifies" the target (shows its
			// name) - harmless.
			{
				int gx = 0;
				int gy = 0;
				gwin->get_shape_location(target, gx, gy);
				int sx = 0;
				int sy = 0;
				gwin->get_win()->game_to_screen(gx - 4, gy - 4, gwin->get_fastmouse(), sx, sy);
				SDL_Event ev       = {};
				ev.type            = SDL_EVENT_MOUSE_BUTTON_DOWN;
				ev.button.button   = SDL_BUTTON_LEFT;
				ev.button.down     = true;
				ev.button.x        = static_cast<float>(sx);
				ev.button.y        = static_cast<float>(sy);
				SDL_PushEvent(&ev);
				ev.type          = SDL_EVENT_MOUSE_BUTTON_UP;
				ev.button.down   = false;
				SDL_PushEvent(&ev);
			}
			// Double-click activation: runs the object's usecode (fill bucket,
			// toggle gate, read sextant, board carriage/boat, etc.).
			// Something standing in the world: say where it is, and whether it
			// looks or lies different afterwards (a hidden door that swings
			// open), as the player sees at once.
			const bool             in_world = !best->get_owner();
			const bool             theirs   = in_world && best == not_ours;
			const Tile_coord       was      = best->get_tile();
			const int              was_shape = best->get_shapenum();
			const int              was_frame = best->get_framenum();
			const Game_object_weak still     = weak_from_obj(best);
			best->activate(Usecode_machine::double_click);
			std::string seen;
			if (in_world) {
				seen = "," + json_int("tx", was.tx) + "," + json_int("ty", was.ty);
				const Game_object_shared now = still.lock();
				const bool changed = !now || now->get_owner() || now->get_shapenum() != was_shape
									 || now->get_framenum() != was_frame || now->get_tile() != was;
				seen += "," + json_bool("changed", changed);
				if (theirs) {
					seen += "," + json_bool("someone_elses", true);
				}
			}
			// A chest or bag that came open shows what it holds, as with "open".
			{
				const Game_object_shared now = still.lock();
				Container_game_object*   box = now ? now->as_container() : nullptr;
				if (box && gwin->get_gump_man()->find_gump(box)) {
					seen += ",\"contents\":" + held_in(box, 4);
				}
			}
			// Not consumed (the item never asked for a click): clear it so it
			// can't answer some later, unrelated click.
			if (ucm && ucm->get_intercept_click_on_item() == target) {
				ucm->intercept_click_on_item(nullptr);
			}
			return "{\"ok\":true,\"did\":\"use\"," + json_str("object", nm) + ","
				   + json_str("on", target->get_name()) + seen + "}";
		}

		if (type == "give") {
			// Hand a carried ITEM to a nearby NPC (the human drags an item onto
			// a person). Used for quests: give evidence, a gift, a delivery, pay
			// someone, etc. params: {"item":"<item>","to":"<npc>"} - 'to'
			// optional (nearest non-party person). Triggers the item's usecode
			// with the NPC as target (so the NPC reacts/quest fires), then
			// transfers the item into the NPC's inventory.
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			string item_name, to_name;
			get_string(action_json, "item", item_name);
			get_string(action_json, "to", to_name);
			std::string ilow = item_name, tlow = to_name;
			std::transform(ilow.begin(), ilow.end(), ilow.begin(), ::tolower);
			std::transform(tlow.begin(), tlow.end(), tlow.begin(), ::tolower);
			if (ilow.empty()) {
				return "{\"ok\":false,\"error\":\"say WHICH item to give: "
					   "{\\\"item\\\":\\\"<name>\\\",\\\"to\\\":\\\"<npc>\\\"}\"}";
			}
			// Only so many of a pile, as with the slider.
			long some = 0;
			get_int(action_json, "count", some);
			// From a companion's things instead of the Avatar's own.
			string from;
			Actor* giver = av;
			if (get_string(action_json, "from", from) && !from.empty() && lower(from) != "me" && lower(from) != "avatar") {
				giver = companion(gwin, lower(from));
				if (!giver) {
					return "{\"ok\":false,\"error\":\"no companion called '" + json_escape(from) + "'\"}";
				}
				if (!with_us(av, giver)) {
					return "{\"ok\":false,\"error\":\"" + json_escape(person_name(giver))
						   + " is too far away\"}";
				}
				Game_object* thing = carried_item(giver, ilow, true);
				if (!thing) {
					return "{\"ok\":false,\"error\":\"" + json_escape(person_name(giver)) + " is not carrying '"
						   + json_escape(ilow) + "'\"}";
				}
				Actor* taker = (tlow.empty() || tlow == "me" || tlow == "avatar") ? av : companion(gwin, tlow);
				if (!taker) {
					return "{\"ok\":false,\"error\":\"a companion's things can only go to you or another "
						   "companion - take it yourself first (to: me)\"}";
				}
				if (some > 0 && some < thing->get_quantity()) {
					Game_object_shared part
							= gwin->get_map()->create_ireg_object(thing->get_shapenum(), thing->get_framenum());
					part->set_flag(Obj_flags::okay_to_take);
					part->modify_quantity(static_cast<int>(some) - 1);    // Also picks its look.
					const std::string pnm = part->get_name();
					if (!put_in_pack(taker, part.get())) {
						return "{\"ok\":false,\"error\":\"no room for it\"}";
					}
					thing->modify_quantity(-static_cast<int>(some));
					return "{\"ok\":true,\"did\":\"give\"," + json_str("item", pnm) + "," + json_str("from", person_name(giver))
						   + "," + json_str("to", taker == av ? "you" : person_name(taker)) + "}";
				}
				const std::string  tname = thing->get_name();
				Game_object_shared keep;
				thing->remove_this(&keep);
				if (!put_in_pack(taker, thing)) {
					giver->add(thing, true);
					return "{\"ok\":false,\"error\":\"no room for it\"}";
				}
				return "{\"ok\":true,\"did\":\"give\"," + json_str("item", tname) + more_of(giver, taker, thing, some) + ","
					   + json_str("from", person_name(giver)) + "," + json_str("to", taker == av ? "you" : person_name(taker)) + "}";
			}
			// Find the recipient (nearest matching person within reach). Party
			// members ARE valid targets now - "give bread to Iolo" transfers the
			// item to a companion (managing party inventory / feeding a hungry
			// member). Non-party targets also fire the item's quest usecode.
			const Tile_coord at = av->get_tile();
			std::vector<Actor*> npcs;
			gwin->get_nearby_npcs(npcs);
			Actor* npc = nullptr;
			int    nbest = 1 << 30;
			for (Actor* a : npcs) {
				if (!a || a == av || a->is_dead()) {
					continue;
				}
				if (!tlow.empty()) {
					std::string l = person_name(a);
					std::transform(l.begin(), l.end(), l.begin(), ::tolower);
					if (l.find(tlow) == std::string::npos) {
						continue;
					}
				}
				const Tile_coord ot = a->get_tile();
				const int d = std::abs(ot.tx - at.tx) + std::abs(ot.ty - at.ty);
				if ((d <= 4 || (!tlow.empty() && a->get_party_id() >= 0 && with_us(av, a))) && d < nbest) {
					nbest = d;
					npc = a;
				}
			}
			if (!npc) {
				return "{\"ok\":false,\"error\":\"no "
					   + std::string(tlow.empty() ? "person" : "such person")
					   + " within reach to give to - stand next to them\"}";
			}
			// Find the item in the avatar's pack.
			Container_game_object* pack = av->get_readied(backpack)
					? av->get_readied(backpack)->as_container()
					: nullptr;
			// The thing named exactly wins over one whose name only holds the
			// word: "give arrows" handed over 8 burst arrows, which blow up
			// among friends, while plain arrows were in the pack too.
			Game_object* item    = nullptr;
			Game_object* partial = nullptr;
			if (pack) {
				std::vector<Container_game_object*> stack{pack};
				while (!stack.empty() && !item) {
					Container_game_object* c = stack.back();
					stack.pop_back();
					Object_iterator it(c->get_objects());
					Game_object* inner;
					while ((inner = it.get_next()) != nullptr) {
						std::string l = inner->get_name();
						std::transform(l.begin(), l.end(), l.begin(), ::tolower);
						if (bare_name(l) == bare_name(ilow)) {
							item = inner;
							break;
						}
						if (!partial && !l.empty() && l.find(ilow) != std::string::npos) {
							partial = inner;
						}
						if (Container_game_object* ic = inner->as_container()) {
							stack.push_back(ic);
						}
					}
				}
			}
			if (!item) {
				// In hand or quiver: bolts, say.
				Game_object* const held = carried_item(av, ilow);
				item = held && bare_name(held->get_name()) == bare_name(ilow) ? held
					   : partial                                                ? partial
																				: held;
			}
			if (!item) {
				return not_carrying(gwin, json_escape(ilow));
			}
			const std::string inm = item->get_name();
			const std::string tnm = person_name(npc);
			if (npc->get_party_id() >= 0) {
				if (some > 0 && some < item->get_quantity()) {
					Game_object_shared part
							= gwin->get_map()->create_ireg_object(item->get_shapenum(), item->get_framenum());
					part->set_flag(Obj_flags::okay_to_take);
					part->modify_quantity(static_cast<int>(some) - 1);    // Also picks its look.
					const std::string pnm = part->get_name();
					if (!put_in_pack(npc, part.get())) {
						return "{\"ok\":false,\"error\":\"no room for it\"}";
					}
					item->modify_quantity(-static_cast<int>(some));
					return "{\"ok\":true,\"did\":\"give\"," + json_str("item", pnm) + "," + json_str("to", tnm) + "}";
				}
			}
			// Trigger the item's usecode with the NPC as the intercepted target
			// (this is how a gift/hand-over fires quest logic), then transfer it.
			Usecode_machine* uc = gwin->get_usecode();
			Game_object* oldtarg;
			Tile_coord*  oldtile;
			uc->save_intercept(oldtarg, oldtile);
			uc->intercept_click_on_item(npc);
			item->activate(Usecode_machine::double_click);
			uc->restore_intercept(oldtarg, oldtile);
			// Ensure the item actually moves to the NPC (if the usecode didn't
			// already consume/move it). If it's still somewhere in our pack,
			// transfer it.
			Container_game_object* owner = item->get_owner();
			bool still_ours = false;
			while (owner) {
				if (static_cast<Game_object*>(owner) == static_cast<Game_object*>(av)) {
					still_ours = true;
					break;
				}
				owner = owner->get_owner();
			}
			if (still_ours) {
				Game_object_shared keep;
				item->remove_this(&keep);
				npc->add(item, false, true);
			}
			return "{\"ok\":true,\"did\":\"give\"," + json_str("item", inm)
				   + (npc->get_party_id() >= 0 && item->get_owner() ? more_of(av, npc, item, some) : "")
				   + "," + json_str("to", tnm) + "}";
		}

		if (type == "set_number") {
			Slider_gump* sg = Slider_gump::get_active();
			if (!sg) {
				return "{\"ok\":false,\"error\":\"no number prompt active\"}";
			}
			long v = 0;
			if (!get_int(action_json, "value", v)) {
				return "{\"ok\":false,\"error\":\"missing value\"}";
			}
			sg->set_value_and_confirm(static_cast<int>(v));
			return "{\"ok\":true,\"did\":\"set_number\"," + json_int("value", v) + "}";
		}

		if (type == "descend") {
			// 'descend' is REMOVED as a tool. To get down off a wall/roof/upper
			// floor, just goto a GROUND tile or a known place - goto is z-aware
			// and routes down stairs/ramps for you.
			return "{\"ok\":false,\"error\":\"there is no 'descend' action - to get "
				   "down, 'goto' a ground tile or a known place by name; goto "
				   "walks you down automatically.\"}";
		}
		if (false && type == "descend") {
			// (old implementation retained under a disabled guard for reference)
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			const Tile_coord at = av->get_tile();
			if (at.tz == 0) {
				return "{\"ok\":true,\"did\":\"descend\",\"already_ground\":true,"
					   "\"note\":\"already at ground level (tz 0)\"}";
			}
			Game_map* gmap = gwin->get_map();
			if (!gmap) {
				return "{\"ok\":false,\"error\":\"no map\"}";
			}
			// Spiral/ring search outward (up to 8 tiles) for the closest
			// standable tile whose elevation is LOWER than where we stand,
			// preferring tz 0. A tile is a valid descent target if the avatar
			// can stand on it at a lower lift.
			auto standable_z = [&](int tx, int ty, int& out_z) -> bool {
				Map_chunk* ch = gmap->get_chunk(tx / c_tiles_per_chunk,
												ty / c_tiles_per_chunk);
				if (!ch) {
					return false;
				}
				ch->setup_cache();
				const int lx = tx % c_tiles_per_chunk;
				const int ly = ty % c_tiles_per_chunk;
				// Probe from ground upward for the lowest standable lift < at.tz.
				for (int z = 0; z < at.tz; ++z) {
					int nl = z;
					if (!ch->is_blocked(2, z, lx, ly, nl, av->get_type_flags(),
										2 /*max_drop*/, 0 /*no rise*/)) {
						out_z = nl;
						return true;
					}
				}
				return false;
			};
			int best_tx = -1, best_ty = -1, best_z = at.tz;
			// Collect ALL lower-ground candidates within a generous radius
			// (a battlement/roof can be large, so the down-ramp may be far),
			// sorted nearest-first and preferring the lowest elevation. Then
			// verify each is actually REACHABLE with the pathfinder and commit
			// to the first that is - this fixes the fortress-gateway trap where
			// the tile cache said tz0 was standable but no path existed, so the
			// avatar 'succeeded' yet never moved.
			struct Cand { int tx, ty, z, d; };
			std::vector<Cand> cands;
			for (int r = 1; r <= 20; ++r) {
				for (int dx = -r; dx <= r; ++dx) {
					for (int dy = -r; dy <= r; ++dy) {
						if (std::max(std::abs(dx), std::abs(dy)) != r) {
							continue;
						}
						const int tx = at.tx + dx, ty = at.ty + dy;
						int z = at.tz;
						if (standable_z(tx, ty, z) && z < at.tz) {
							cands.push_back({tx, ty, z, std::abs(dx) + std::abs(dy)});
						}
					}
				}
				// Once we have several ground candidates, stop widening.
				if (cands.size() >= 12) {
					break;
				}
			}
			// Nearest first; break ties toward lower elevation.
			std::sort(cands.begin(), cands.end(), [](const Cand& a, const Cand& b) {
				return a.d != b.d ? a.d < b.d : a.z < b.z;
			});
			bool committed = false;
			for (const Cand& c : cands) {
				// walk_path_to_tile returns true only if a real A* path exists.
				if (agent_walk_to(av, Tile_coord(c.tx, c.ty, c.z),
										  1000 / 4, 0)) {
					best_tx = c.tx;
					best_ty = c.ty;
					best_z = c.z;
					committed = true;
					break;
				}
			}
			if (!committed) {
				// No reachable descent found from here. Tell the agent to move
				// to a different edge of the platform and try again - it is NOT
				// physically trapped, the ramp is just elsewhere.
				return "{\"ok\":false,\"error\":\"no REACHABLE way down from this "
					   "spot - the ramp/stairs down are elsewhere on this level. "
					   "Walk to a different edge (try moving several steps in one "
					   "direction) then descend again.\"}";
			}
			std::ostringstream os;
			os << "{\"ok\":true,\"did\":\"descend\","
			   << json_int("to_tx", best_tx) << ',' << json_int("to_ty", best_ty)
			   << ',' << json_int("to_tz", best_z) << ',' << json_int("from_tz", at.tz)
			   << "}";
			return os.str();
		}

		if (type == "move") {
			close_windows(gwin);    // an open container window blocks walking
			// Tile-based movement. Accepts EITHER a compass direction
			//   {"type":"move","dir":"n|s|e|w|ne|nw|se|sw","steps":<n>}
			// (walks <n> tiles that way, default 1), OR explicit GAME-TILE
			// coordinates
			//   {"type":"move","tx":<x>,"ty":<y>[,"tz":<z>]}
			// Nothing here depends on screen size or pixel coordinates: the
			// target is a world tile and the engine's A* pathfinder
			// (walk_path_to_tile) routes to it, exactly like "goto".
			Actor* av = gwin->get_main_actor();
			if (!av) {
				return "{\"ok\":false,\"error\":\"no avatar\"}";
			}
			long speed = 200;
			get_int(action_json, "speed", speed);
			const Tile_coord me = av->get_tile();

			long       dtx = 0;
			long       dty = 0;
			bool       have_tile = false;
			Tile_coord dest(me.tx, me.ty, me.tz);

			if (get_int(action_json, "tx", dtx) && get_int(action_json, "ty", dty)) {
				// Explicit game-tile target.
				long dtz = me.tz;
				get_int(action_json, "tz", dtz);
				dest = Tile_coord(
						static_cast<int>(dtx), static_cast<int>(dty),
						static_cast<int>(dtz));
				have_tile = true;
			} else {
				// Compass direction + step count -> a tile offset from here.
				string dir;
				get_string(action_json, "dir", dir);
				long steps = 1;
				get_int(action_json, "steps", steps);
				if (steps < 1) {
					steps = 1;
				}
				int ddx = 0;
				int ddy = 0;    // screen/world: north = -y, south = +y.
				if (dir.find('n') != string::npos) {
					ddy = -1;
				}
				if (dir.find('s') != string::npos) {
					ddy = 1;
				}
				if (dir.find('e') != string::npos) {
					ddx = 1;
				}
				if (dir.find('w') != string::npos) {
					ddx = -1;
				}
				if (ddx == 0 && ddy == 0) {
					return "{\"ok\":false,\"error\":\"bad direction (use "
						   "n/s/e/w/ne/nw/se/sw or tx,ty)\"}";
				}
				dest = Tile_coord(
						(me.tx + ddx * static_cast<int>(steps) + c_num_tiles)
								% c_num_tiles,
						(me.ty + ddy * static_cast<int>(steps) + c_num_tiles)
								% c_num_tiles,
						me.tz);
			}

			// Report whether the immediately-adjacent tile toward the target is
			// occupied, so a one-step move gets a "blocked" signal.
			bool blocked = false;
			if (Game_map* gmap = gwin->get_map()) {
				const int sx = (dest.tx > me.tx) - (dest.tx < me.tx);
				const int sy = (dest.ty > me.ty) - (dest.ty < me.ty);
				if (sx != 0 || sy != 0) {
					const Tile_coord adj(
							(me.tx + sx + c_num_tiles) % c_num_tiles,
							(me.ty + sy + c_num_tiles) % c_num_tiles, me.tz);
					blocked = gmap->is_tile_occupied(adj);
				}
			}

			const bool walking = agent_walk_to(av, 
					dest, static_cast<int>(speed));
			string r = "{\"ok\":true,\"did\":\"move\",";
			r += json_int("tx", dest.tx) + "," + json_int("ty", dest.ty) + ",";
			r += json_bool("walking", walking) + ",";
			r += json_bool("blocked", blocked) + "}";
			ignore_unused_variable_warning(have_tile);
			return r;
		}

		if (type == "play_music") {
			// Start (and optionally loop) a music track. Defaults to a town
			// theme, looping - so the stream always has music. Uses the same
			// engine API the game uses for background music.
			long track  = 9;    // BG town/tavern-ish theme via game_music()
			long repeat = 1;
			get_int(action_json, "track", track);
			get_int(action_json, "repeat", repeat);
			Audio* audio = Audio::get_ptr();
			if (!audio) {
				return "{\"ok\":false,\"error\":\"no audio\"}";
			}
			audio->start_music(
					Audio::game_music(static_cast<int>(track)), repeat != 0);
			return string("{\"ok\":true,\"did\":\"play_music\",")
				   + json_int("track", static_cast<int>(track)) + ","
				   + json_bool("repeat", repeat != 0) + "}";
		}

		if (type == "screenshot") {
			return screenshot();
		}

		return "{\"ok\":false,\"error\":\"unknown action type\"}";
	}

	string handle_request(const string& request_json) {
		string cmd;
		if (!get_string(request_json, "cmd", cmd)) {
			return "{\"ok\":false,\"error\":\"missing cmd\"}";
		}
		if (cmd == "observe") {
			return observe();
		}
		if (cmd == "act") {
			string action;
			if (!get_object(request_json, "action", action)) {
				return "{\"ok\":false,\"error\":\"missing action object\"}";
			}
			return act(action);
		}
		if (cmd == "talk") {
			run_time();
			// Return a sentinel; the server acks then calls begin_conversation
			// so the client is free to send "answer" actions during the
			// (blocking) conversation loop.
			string name;
			get_string(request_json, "name", name);
			const string err = talk_check(name);
			if (!err.empty()) {
				return err;
			}
			return "@TALK@" + name;
		}
		if (cmd == "ping") {
			return "{\"ok\":true,\"pong\":true}";
		}
		if (cmd == "buildings") {
			long r = 40;
			get_int(request_json, "radius", r);
			return buildings(static_cast<int>(std::max(8L, std::min(r, 64L))));
		}
		if (cmd == "screenshot") {
			return screenshot();
		}
		return "{\"ok\":false,\"error\":\"unknown cmd\"}";
	}

	// Capture the current game screen to a fixed file and return its path, so
	// an external (more capable) agent can visually inspect what the engine is
	// actually rendering and compare it against the JSON observation. Overwrites
	// the same file each call.
	// Buildings around the avatar: connected groups of ROOFED ground tiles
	// (Map_chunk::is_roof - the same test Exult uses to hide roofs when you
	// walk in). A person sees a town as streets and buildings; the agent only
	// had coordinates and single remembered tiles, so "find Christopher's
	// house" had nothing to search. For each: outline, doors, whether there's
	// an upper floor / stairs, notable contents, and who is inside now.
	string buildings(int R) {
		Game_window* gwin = Game_window::get_instance();
		Actor*       av   = gwin ? gwin->get_main_actor() : nullptr;
		Game_map*    gmap = gwin ? gwin->get_map() : nullptr;
		if (!av || !gmap) {
			return "{\"ok\":false,\"error\":\"no avatar\"}";
		}
		const Tile_coord at   = av->get_tile();
		const int        side = 2 * R + 1;
		std::vector<signed char> roof(side * side, 0);
		auto idx = [&](int x, int y) { return y * side + x; };
		for (int y = 0; y < side; ++y) {
			for (int x = 0; x < side; ++x) {
				const int tx = (at.tx - R + x + c_num_tiles) % c_num_tiles;
				const int ty = (at.ty - R + y + c_num_tiles) % c_num_tiles;
				Map_chunk* ch = gmap->get_chunk(tx / c_tiles_per_chunk, ty / c_tiles_per_chunk);
				if (!ch) {
					continue;
				}
				ch->setup_cache();
				roof[idx(x, y)] = ch->is_roof(tx % c_tiles_per_chunk, ty % c_tiles_per_chunk, 0) < 31;
			}
		}
		// Everything nearby once; sorted into buildings below.
		Game_object_vector objs;
		Game_object::find_nearby(objs, at, -1, R, 128);
		Actor_vector people;
		Game_object::find_nearby_actors(people, at, -1, R, 8);

		std::vector<int> label(side * side, -1);
		std::ostringstream os;
		os << "{\"ok\":true,\"buildings\":[";
		int nb = 0;
		for (int sy = 0; sy < side; ++sy) {
			for (int sx = 0; sx < side; ++sx) {
				if (!roof[idx(sx, sy)] || label[idx(sx, sy)] >= 0) {
					continue;
				}
				// Flood-fill this roofed area (4-connected).
				std::vector<std::pair<int, int>> stack{{sx, sy}};
				label[idx(sx, sy)] = nb;
				int x0 = sx, x1 = sx, y0 = sy, y1 = sy, area = 0;
				std::set<std::pair<int, int>> tiles;
				while (!stack.empty()) {
					auto [x, y] = stack.back();
					stack.pop_back();
					++area;
					tiles.insert({at.tx - R + x, at.ty - R + y});
					x0 = std::min(x0, x); x1 = std::max(x1, x);
					y0 = std::min(y0, y); y1 = std::max(y1, y);
					static const int d4[4][2] = {{1, 0}, {-1, 0}, {0, 1}, {0, -1}};
					for (auto& d : d4) {
						const int nx = x + d[0], ny = y + d[1];
						if (nx < 0 || ny < 0 || nx >= side || ny >= side) {
							continue;
						}
						if (roof[idx(nx, ny)] && label[idx(nx, ny)] < 0) {
							label[idx(nx, ny)] = nb;
							stack.push_back({nx, ny});
						}
					}
				}
				if (area < 12) {
					continue;    // a tree canopy, an awning - not a building
				}
				const int bx0 = at.tx - R + x0, bx1 = at.tx - R + x1;
				const int by0 = at.ty - R + y0, by1 = at.ty - R + y1;
				auto inside = [&](const Tile_coord& t) {
					return tiles.count({t.tx, t.ty}) > 0;
				};
				auto near_edge = [&](const Tile_coord& t) {
					return t.tx >= bx0 - 1 && t.tx <= bx1 + 1 && t.ty >= by0 - 1 && t.ty <= by1 + 1;
				};
				std::map<std::string, int> contents;
				std::string doors;
				bool upper = false, stairs = false;
				for (Game_object* o : objs) {
					if (!o || o->as_actor()) {
						continue;
					}
					const Tile_coord ot = o->get_tile();
					const Shape_info& info = o->get_info();
					if (info.is_door() && near_edge(ot)) {
						if (!doors.empty()) {
							doors += ',';
						}
						doors += "[" + std::to_string(ot.tx) + "," + std::to_string(ot.ty) + "]";
						continue;
					}
					if (!inside(ot)) {
						continue;
					}
					std::string nm = agent_obj_name(o);
					std::string low = nm;
					std::transform(low.begin(), low.end(), low.begin(), ::tolower);
					if (low.find("stair") != std::string::npos || low.find("ladder") != std::string::npos) {
						stairs = true;
					}
					if (info.get_shape_class() == Shape_info::building) {
						continue;    // walls, floors, roofs
					}
					if (ot.tz >= 5) {
						upper = true;
					}
					if (nm.empty() || low.find("wall") != std::string::npos
						|| low.find("floor") != std::string::npos
						|| low.find("roof") != std::string::npos) {
						continue;
					}
					++contents[nm];
				}
				std::string who;
				for (Actor* a : people) {
					if (!a || a == av || a->is_dead() || !inside(a->get_tile())) {
						continue;
					}
					if (!who.empty()) {
						who += ',';
					}
					who += "\"" + json_escape(person_name(a)) + "\"";
				}
				// Notable contents first (containers, beds, work gear), max 14.
				std::vector<std::pair<std::string, int>> items(contents.begin(), contents.end());
				std::sort(items.begin(), items.end(), [](auto& a, auto& b) { return a.second > b.second; });
				if (nb) {
					os << ',';
				}
				os << '{' << json_int("x0", bx0) << ',' << json_int("y0", by0) << ','
				   << json_int("x1", bx1) << ',' << json_int("y1", by1) << ','
				   << json_int("area", area) << ',' << "\"doors\":[" << doors << "],"
				   << json_bool("upper_floor", upper) << ',' << json_bool("stairs", stairs)
				   << ",\"contents\":{";
				int ni = 0;
				for (auto& [nm, n] : items) {
					if (ni >= 14) {
						break;
					}
					os << (ni++ ? "," : "") << '"' << json_escape(nm) << "\":" << n;
				}
				os << "},\"people\":[" << who << "]}";
				++nb;
			}
		}
		os << "]}";
		return os.str();
	}

	string screenshot() {
		Game_window* gwin = Game_window::get_instance();
		if (!gwin || !gwin->get_win()) {
			return "{\"ok\":false,\"error\":\"no window\"}";
		}
		const string dir = get_system_path("<SAVEGAME>");
		const string path = dir + "/agent_shot.png";
		SDL_IOStream* dst = SDL_IOFromFile(path.c_str(), "wb");
		if (!dst) {
			return "{\"ok\":false,\"error\":\"cannot open output file\"}";
		}
		// Force a fresh repaint into the window backbuffer before capturing.
		// During blocking engine loops (notably the conversation answer loop),
		// the main render loop is not repainting, so without this the capture
		// would re-dump a STALE frame (the screen looks frozen even as the game
		// state advances). paint() redraws the world/gumps; show() flushes it to
		// the window surface that screenshot() reads.
		gwin->paint();
		gwin->get_win()->show();
		const bool ok = gwin->get_win()->screenshot(dst, false);
		// screenshot() closes dst via SDL_SaveBMP/IMG path; guard anyway.
		if (ok) {
			return "{\"ok\":true,\"did\":\"screenshot\"," + json_str("path", path) + "}";
		}
		return "{\"ok\":false,\"error\":\"screenshot failed\"}";
	}

	// The person "talk" would address: name match (case-insensitive
	// substring) if given, else the nearest living NPC. nullptr if none.
	Actor* talk_target(const string& name) {
		Game_window* gwin = Game_window::get_instance();
		Actor*       av   = gwin ? gwin->get_main_actor() : nullptr;
		if (!av) {
			return nullptr;
		}
		// Find the target NPC: matching name if given, else the nearest.
		std::vector<Actor*> npcs;
		gwin->get_nearby_npcs(npcs);
		const Tile_coord at = av->get_tile();
		Actor*           best = nullptr;
		int              best_d = 1 << 30;
		for (Actor* npc : npcs) {
			if (!npc || npc == av || npc->is_dead() || npc_out_of_sight(npc)) {
				continue;
			}
			if (!name.empty()) {
				// Case-insensitive substring match on the NPC's name.
				string nm = person_name(npc);
				string a  = nm;
				string b  = name;
				std::transform(a.begin(), a.end(), a.begin(), ::tolower);
				std::transform(b.begin(), b.end(), b.begin(), ::tolower);
				if (a.find(b) == string::npos) {
					continue;
				}
			}
			const Tile_coord nt = npc->get_tile();
			int              d  = std::abs(nt.tx - at.tx) + std::abs(nt.ty - at.ty);
			// Several people share a name ("shopkeeper"): one who is awake
			// before one asleep in bed, however near the sleeper is.
			if (npc->get_flag(Obj_flags::asleep)
				|| npc->get_schedule_type() == Schedule::sleep) {
				d += 10000;
			}
			// Nobody named: whoever is here to be met, not the companion who
			// stands next to us wherever we go.
			if (name.empty() && npc->is_in_party()) {
				d += 5000;
			}
			if (best_d < 0 || d < best_d) {
				best_d = d;
				best   = npc;
			}
		}
		return best;
	}

	// Error reply for a talk whose person isn't here, or "" if they are.
	// Checked BEFORE the bridge acks "starting": a talk to someone who has
	// walked off (an NPC's schedule moves them) used to ack and then quietly
	// fail, and the model "talked" to an absent Mayor 30+ times.
	string talk_check(const string& name) {
		// One conversation at a time. A talk sent during another one ran nested
		// inside it and used up its answer choices; the first one then waited
		// for an answer to an empty menu, with the game stopped for good.
		if (Usecode_machine* uc = Game_window::get_instance()->get_usecode()) {
			Conversation* conv = uc->get_conversation();
			if (conv && (conv->get_num_faces_on_screen() > 0 || conv->is_npc_text_pending())) {
				return "{\"ok\":false,\"error\":\"you are IN A CONVERSATION (the game is "
					   "paused) - 'talk' does nothing here.\",\"in_conversation\":true}";
			}
			if (uc->in_usecode()) {
				return "{\"ok\":false,\"error\":\"something else is still going on in the "
					   "game (a map, a sign or a scene) - 'talk' does nothing yet.\"}";
			}
		}
		if (Actor* me = Game_window::get_instance()->get_main_actor(); me && !me->can_act()) {
			return "{\"ok\":false,\"cannot_act\":true,\"error\":\"you cannot talk: you are "
				   "unconscious, asleep or paralyzed\"}";
		}
		if (talk_target(name)) {
			return string();
		}
		Game_window* gwin = Game_window::get_instance();
		std::vector<Actor*> npcs;
		if (gwin) {
			gwin->get_nearby_npcs(npcs);
		}
		std::string seen;
		Actor* av = gwin ? gwin->get_main_actor() : nullptr;
		for (Actor* a : npcs) {
			if (a && a != av && !a->is_dead() && npc_out_of_sight(a) && !name.empty()) {
				std::string l = person_name(a);
				std::string w = name;
				std::transform(l.begin(), l.end(), l.begin(), ::tolower);
				std::transform(w.begin(), w.end(), w.begin(), ::tolower);
				if (l.find(w) != std::string::npos) {
					return "{\"ok\":false,\"error\":\"" + json_escape(
							"You can't see " + person_name(a) + " from out here - "
							"they are inside a building. Go in through its door "
							"first, then talk.") + "\"}";
				}
			}
			if (a && a != av && !a->is_dead() && !a->get_name().empty() && !npc_out_of_sight(a)) {
				seen += (seen.empty() ? "" : ", ") + person_name(a);
			}
		}
		return "{\"ok\":false,\"error\":\"" + json_escape(
				(name.empty() ? std::string("No one") : "'" + name + "' is not")
				+ " near enough to talk to - people move around on their own "
				"schedules. People you can see now: "
				+ (seen.empty() ? std::string("nobody") : seen)
				+ ". To find someone, ask others where they are or look for "
				"them at home, work or the inn.") + "\"}";
	}

	// Run the activation that "use" put off (see @USE@): blocks while the map
	// is up, the bridge being serviced from the engine's click loop meanwhile.
	void run_deferred_use() {
		Game_object* obj  = g_llm_deferred_use;
		g_llm_deferred_use = nullptr;
		if (obj) {
			obj->activate(Usecode_machine::double_click);
		}
	}

	bool begin_conversation(const string& name) {
		Game_window* gwin = Game_window::get_instance();
		if (!gwin) {
			return false;
		}
		Actor* av = gwin->get_main_actor();
		if (!av) {
			return false;
		}
		Actor* best = talk_target(name);		if (!best) {
			return false;
		}
		// A double-click on a party member shows their inventory instead of
		// starting a conversation when gumps are already open (or in combat).
		// Close any open gumps first so the activation converses instead.
		Gump_manager* gm = gwin->get_gump_man();
		if (gm && gm->showing_gumps(true)) {
			gm->close_all_gumps();
		}
		// Double-click activation (event 1) starts the NPC's conversation.
		best->activate(1);
		return true;
	}

}    // namespace LLM_agent

// The main colour of a shape's picture in daylight, as one would call it.
std::string LLM_agent_colour_of(int shapenum, int framenum) {
	static std::map<std::pair<int, int>, std::string> known;
	const auto                                        key   = std::make_pair(shapenum, framenum);
	const auto                                        found = known.find(key);
	if (found != known.end()) {
		return found->second;
	}
	std::string& colour = known[key];
	Shape_frame* frame  = ShapeID(shapenum, framenum).get_shape();
	const U7multiobject pal_file(PALETTES_FLX, PATCH_PALETTES, PALETTE_DAY);
	size_t              pal_len = 0;
	const auto          pal     = pal_file.retrieve(pal_len);
	if (!frame || !pal || pal_len < 768) {
		return colour;
	}
	const int     w = frame->get_width();
	const int     h = frame->get_height();
	Image_buffer8 pic(w, h);
	pic.fill8(255);
	frame->paint_rle(&pic, frame->get_xleft(), frame->get_yabove());
	std::map<std::string, double> weight;
	for (int y = 0; y < h; ++y) {
		for (int x = 0; x < w; ++x) {
			const int at = pic.get_pixel8(x, y);
			if (at == 255) {
				continue;
			}
			const double r   = pal[at * 3] / 63.0;
			const double g   = pal[at * 3 + 1] / 63.0;
			const double b   = pal[at * 3 + 2] / 63.0;
			const double hi  = std::max({r, g, b});
			const double lo  = std::min({r, g, b});
			const double sat = hi > 0 ? (hi - lo) / hi : 0;
			if (hi < 0.2) {
				weight["black"] += 0.3;
			} else if (sat < 0.25) {
				weight["white"] += 0.3 * hi;
			} else {
				double hue = hi == r ? (g - b) / (hi - lo) : hi == g ? 2 + (b - r) / (hi - lo) : 4 + (r - g) / (hi - lo);
				hue        = hue < 0 ? hue * 60 + 360 : hue * 60;
				weight[hue < 18 || hue >= 335 ? "red"
					   : hue < 44             ? "orange"
					   : hue < 70             ? "yellow"
					   : hue < 165            ? "green"
					   : hue < 255            ? "blue"
											  : "purple"]
						+= sat;
			}
		}
	}
	double most = 0;
	for (const auto& one : weight) {
		if (one.second > most) {
			most   = one.second;
			colour = one.first;
		}
	}
	std::cout << "Colour of shape " << shapenum << " frame " << framenum << ": " << colour;
	for (const auto& one : weight) {
		std::cout << ' ' << one.first << ' ' << one.second;
	}
	std::cout << std::endl;
	return colour;
}

// Global-scope shim so usecode (intrinsics.cc) can stash the most recent sign
// text without needing the LLM_agent namespace.
void LLM_agent_set_last_sign_text(const std::string& text) {
	LLM_agent::g_llm_last_sign_text = text;
	// Somebody spoke before the writing came up: "read" has been answered, and
	// its click went to the speech.
	if (LLM_agent::Agent_replied_early() && !text.empty()) {
		LLM_agent::g_llm_late_text = text;
		LLM_agent::g_llm_late_count++;
		LLM_agent::push_click();
	}
}

// A crystal ball or the orrery viewer shows tile (tx,ty) of the map now in use,
// and waits for a click. Keep it up long enough to be seen, and tell what is in it.
void LLM_agent_view_opened(int tx, int ty, int tiles_w, int tiles_h) {
	if (!LLM_agent::Agent_server_running()) {
		return;
	}
	// The click that "use" queued would close it at once.
	SDL_FlushEvents(SDL_EVENT_MOUSE_BUTTON_DOWN, SDL_EVENT_MOUSE_BUTTON_UP);
	LLM_agent::g_llm_view_until = SDL_GetTicks() + 7000;

	Game_object_vector things;
	const Tile_coord   centre(tx, ty, 0);
	Game_object::find_nearby(things, centre, -1, std::max(tiles_w, tiles_h) / 2, 0);
	struct Seen {
		int         dist;
		std::string text;
	};
	std::vector<Seen> seen;
	for (Game_object* o : things) {
		if (!o || o->is_egg()) {
			continue;
		}
		const std::string name = o->get_name();
		const Tile_coord  t    = o->get_tile();
		const int         dx   = t.tx - tx;
		const int         dy   = t.ty - ty;
		// The view leaves out everything above lift 3: roofs and upper floors.
		if (name.empty() || t.tz >= 4 || std::abs(dx) > tiles_w / 2 || std::abs(dy) > tiles_h / 2) {
			continue;
		}
		std::string where;
		if (dy) {
			where += std::to_string(std::abs(dy)) + (dy < 0 ? "N" : "S");
		}
		if (dx) {
			where += (where.empty() ? "" : " ") + std::to_string(std::abs(dx)) + (dx < 0 ? "W" : "E");
		}
		seen.push_back({dx * dx + dy * dy, name + " " + (where.empty() ? std::string("in the middle") : where)});
	}
	std::sort(seen.begin(), seen.end(), [](const Seen& a, const Seen& b) {
		return a.dist < b.dist;
	});
	std::string text;
	for (size_t i = 0; i < seen.size() && i < 24; i++) {
		text += (i ? ", " : "") + seen[i].text;
	}
	LLM_agent::g_llm_late_target = "view";
	LLM_agent::g_llm_late_text   = text.empty() ? "nothing with a name" : text;
	LLM_agent::g_llm_late_count++;
}

void LLM_agent_view_closed() {
	LLM_agent::g_llm_view_until = 0;
}

// Called every frame, also while the game waits for a click.
void LLM_agent_view_tick() {
	if (LLM_agent::g_llm_view_until && SDL_GetTicks() >= LLM_agent::g_llm_view_until) {
		LLM_agent::g_llm_view_until = SDL_GetTicks() + 1000;    // again, if somebody took the click
		LLM_agent::push_click();
	}
}

void LLM_agent_map_opened() {
	if (!LLM_agent::Agent_server_running()) {
		return;
	}
	// Any click already waiting would close the map at once.
	SDL_FlushEvents(SDL_EVENT_MOUSE_BUTTON_DOWN, SDL_EVENT_MOUSE_BUTTON_UP);
	LLM_agent::g_llm_map_shot.clear();
	Game_window* gwin = Game_window::get_instance();
	if (gwin && gwin->get_win()) {
		const std::string path = get_system_path("<SAVEGAME>") + "/agent_map.png";
		SDL_IOStream*     dst  = SDL_IOFromFile(path.c_str(), "wb");
		if (dst) {
			gwin->get_win()->show();
			if (gwin->get_win()->screenshot(dst, false)) {
				LLM_agent::g_llm_map_shot = path;
			}
		}
	}
	LLM_agent::g_llm_map_open = true;
}

void LLM_agent_map_closed() {
	LLM_agent::g_llm_map_open = false;
}

#endif /* USE_LLM_AGENT */
