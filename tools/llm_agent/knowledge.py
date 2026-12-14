"""knowledge.py - Structured, queryable knowledge base for the Exult agent.

Maintains three things the LLM builds up as it plays:

  * QUESTS   - goals the agent discovers. Each quest has an id, title, status,
               priority (1 = highest), free-form notes, and optional
               dependencies (ids of quests that must be 'done' first). The KB
               computes which quests are *actionable* (active and not blocked by
               unfinished prerequisites) and sorts them by priority.
  * NPCS     - per-NPC notes (what they said, what they want, leads they gave)
               plus how many times we've spoken to them.
  * TRAIL    - the ways you have walked, so a long trip can follow them again.

The LLM manipulates this via meta-tools (add_quest/update_quest/note_npc/query),
and the driver feeds a compact, priority-sorted summary back into each prompt so
the agent works on quests opportunistically but with awareness of priority and
prerequisites.  Nothing here is game-specific.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    return s[:40] or "quest"


class KnowledgeBase:
    ADVICE = True       # add tips to the log (the driver's --advice)

    def __init__(self) -> None:
        # id -> {id,title,status,priority,notes,depends_on:[ids]}
        self.quests: dict[str, dict] = {}
        # name -> {name, times_talked, notes:[str]}
        self.npcs: dict[str, dict] = {}
        # Shared TOPIC knowledge base: cross-cutting subjects the world talks
        # about (e.g. "Fellowship", "Batlin", "the gargoyles", "murder"), keyed
        # by a slug. Each aggregates what MULTIPLE npcs said about it, so the
        # agent can understand a theme across everyone, not just per-person.
        # slug -> {name, mentions:[{npc,said}], npcs:[names], first_step,last_step}
        self.topics: dict[str, dict] = {}
        # Persistent "mental map": discovered places (towns, buildings, caves,
        # landmarks) as name -> {name, tx, ty, kind, notes}. Grows over time so
        # the agent can navigate a large multi-region world.
        self.places: dict[str, dict] = {}
        # Coarse fog-of-war of explored area: a set of visited CELLS (tiles
        # rounded to a grid) keyed per map region, so it stays compact even
        # across the whole world and naturally handles many towns/dungeons.
        # Stored as {region_key: [ "cx,cy", ... ]}. Cell size = MAP_CELL tiles.
        self.MAP_CELL = 8
        self.visited_cells: dict[str, list] = {}
        # Where a ladder or the like at "tx,ty" took us: [tx, ty, tz].
        self.stairs_to: dict[str, list] = {}
        # Rolling window of recent conversation exchanges (kept fairly long -
        # dialogue carries the story/clues). Each: {"npc":str,"said":str} or
        # {"me":str} for the answer the agent chose.
        self.dialogue_history: list[dict] = []
        # Short rolling window of meaningful actions taken (open/pickup/etc).
        self.action_history: list = []
        # Persistent, monotonic turn counter (survives restarts) so action-log
        # turn numbers always increase across runs.
        self.turn_counter: int = 0
        # NPC number (from the engine) -> the name we last saw it under, so a
        # "peasant" who becomes "Petre" once met is known to be one person.
        self.npc_ids: dict = {}
        # Turn the agent last rewrote its plot summary (None = unknown/old).
        self.plot_summary_turn = None
        # The quest the agent has declared it is currently working on (via the
        # set_current_quest tool). Tagged onto action-log entries.
        self.current_quest: "str | None" = None
        # Persistent HINT history: every operator hint ever given, with the
        # step it was given at. Hints are guidance from the human and are high
        # value - we keep them all (cheap) so the agent can recall earlier
        # steering even long after a hint's short "active" window expires.
        # Each: {"step":int, "text":str}
        self.hints: list[dict] = []
        # Ways walked: points, and which point was walked to from which.
        self.trail: dict = {"nodes": [], "edges": []}
        # What has happened since the plot summary was last written.
        self.summary_news: list[str] = []
        # Leads: people/places an NPC told us to go to ("speak with Gilberto",
        # "ask Christopher's son"), until we meet/visit them or they expire.
        self.leads: list[dict] = []
        self.party: set = set()               # companions (not "people seen inside")
        self.opened_things: list[str] = []    # names of containers/doors opened
        # Building directory: id ("B3") -> outline, doors, floors, contents,
        # who was seen inside (and when), whether we've been in.
        self.buildings: dict = {}
        # Rolling EPISODIC SUMMARY: a compact running gist of older events that
        # have scrolled out of the raw dialogue/action windows. This is how we
        # keep clues/story alive within a bounded token budget - old detail is
        # compressed into this text instead of being dropped outright.
        self.episodic_summary: str = ""
        # TOOL-CALL STATS: how the agent is spending its turns, so we can see
        # health at a glance (e.g. many parse failures = model output problem,
        # many errors on a tool = a stuck pattern). Structure:
        #   {"turns":int, "parse_fail":int,
        #    "tools": {name: {"calls":int, "ok":int, "err":int}}}
        self.tool_stats: dict = {"turns": 0, "parse_fail": 0, "tools": {}}
        # Spots the agent already searched and found EMPTY, so it doesn't keep
        # returning to the same looted body/container. name -> {tx,ty}.
        self.searched_empty: dict = {}
        # DURABLE lifetime activity tally (survives runs) so the agent can see
        # what KINDS of actions it has actually done - notably whether it has
        # ever physically SEARCHED a container or PICKED UP an item, vs only
        # talking. verb -> count.
        self.lifetime_activity: dict = {}

    # ----- persistence ---------------------------------------------------
    def to_dict(self) -> dict:
        return {"quests": self.quests, "npcs": self.npcs,
                "dialogue_history": self.dialogue_history,
                "action_history": self.action_history,
                "current_quest": self.current_quest,
                "turn_counter": self.turn_counter,
                "npc_ids": self.npc_ids,
                "plot_summary_turn": self.plot_summary_turn,
                "visited_cells": self.visited_cells,
                "stairs_to": self.stairs_to,
                "places": self.places,
                "hints": self.hints,
                "trail": self.trail,
                "summary_news": self.summary_news,
                "leads": self.leads,
                "opened_things": self.opened_things,
                "buildings": self.buildings,
                "episodic_summary": self.episodic_summary,
                "tool_stats": self.tool_stats,
                "topics": self.topics,
                "searched_empty": self.searched_empty,
                "lifetime_activity": self.lifetime_activity}

    @classmethod
    def load(cls, path: Optional[str]) -> "KnowledgeBase":
        kb = cls()
        if not path or not os.path.isfile(path):
            return kb
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            kb.quests = dict(data.get("quests", {}))
            kb.npcs = dict(data.get("npcs", {}))
            # "Lord_British" is how the game data spells it: the same person as
            # "Lord British", so keep one record (the one with the talks in it).
            for _old in [n for n in kb.npcs if "_" in n]:
                _rec, _name = kb.npcs.pop(_old), _old.replace("_", " ")
                _have = kb.npcs.get(_name)
                if not _have or _rec.get("times_talked", 0) > _have.get("times_talked", 0):
                    kb.npcs[_name] = dict(_rec, name=_name)
            kb.topics = dict(data.get("topics", {}))
            kb.searched_empty = dict(data.get("searched_empty", {}))
            kb.lifetime_activity = dict(data.get("lifetime_activity", {}) or {})
            kb.dialogue_history = list(data.get("dialogue_history", []))
            kb.action_history = list(data.get("action_history", []))
            kb.current_quest = data.get("current_quest") or None
            kb.visited_cells = dict(data.get("visited_cells", {}) or {})
            kb.stairs_to = dict(data.get("stairs_to", {}) or {})
            kb.turn_counter = int(data.get("turn_counter", 0) or 0)
            # Safety: never let the counter be BELOW the highest turn already in
            # the action log (guarantees monotonic increase even if the saved
            # counter is stale/missing from an older memory file).
            for _e in kb.action_history:
                if isinstance(_e, dict):
                    kb.turn_counter = max(kb.turn_counter,
                                          int(_e.get("turn_to", _e.get("turn", 0)) or 0))
            kb.places = dict(data.get("places", {}))
            kb.hints = list(data.get("hints", []))
            kb.trail = dict(data.get("trail") or {"nodes": [], "edges": []})
            kb.summary_news = list(data.get("summary_news") or [])
            kb.leads = list(data.get("leads", []))
            kb.opened_things = list(data.get("opened_things", []))
            kb.buildings = dict(data.get("buildings", {}))
            kb.npc_ids = dict(data.get("npc_ids", {}))
            kb.plot_summary_turn = data.get("plot_summary_turn")
            # Re-read what people said, so leads the tracker learned to spot
            # later (e.g. "the key to Father's chest") aren't lost for
            # dialogue heard before it existed. Resolved ones are skipped.
            for _nm, _rec in kb.npcs.items():
                for _t in _rec.get("transcript", []):
                    if _t.get("said"):
                        kb.note_leads(_nm, _t["said"])
            kb.episodic_summary = str(data.get("episodic_summary", "") or "")
            kb._tidy_old_records(data)
            ts = data.get("tool_stats") or {}
            kb.tool_stats = {"turns": int(ts.get("turns", 0)),
                             "parse_fail": int(ts.get("parse_fail", 0)),
                             "tools": dict(ts.get("tools", {}))}
        except (OSError, ValueError):
            pass
        return kb

    def save(self, path: Optional[str]) -> None:
        if not path:
            return
        try:
            # Write beside it, then swap: a kill in mid-write must not leave
            # half a file where the agent's whole memory was.
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f, indent=2)
            os.replace(tmp, path)
        except OSError:
            pass

    # ----- quests --------------------------------------------------------
    @staticmethod
    def _title_words(title: str) -> set:
        stop = {"the","a","an","to","of","and","on","in","with","about","for",
                "from","at","investigate","follow","up","gather","leads","find",
                "speak","talk","ask","get","go"}
        words = re.findall(r"[a-z0-9]+", (title or "").lower())
        return {w for w in words if w not in stop and len(w) > 2}

    def _find_similar_quest(self, title: str) -> Optional[str]:
        """Return the id of an existing OPEN quest that is a near-duplicate of
        `title` (shares most significant words), else None. Prevents the log
        filling with 'Investigate X' / 'Find X' / 'X in Britain' variants."""
        want = self._title_words(title)
        if not want:
            return None
        for qid, q in self.quests.items():
            if q.get("status") == "done":
                continue
            have = self._title_words(q.get("title", ""))
            if not have:
                continue
            overlap = want & have
            # Near-duplicate if the significant words substantially overlap.
            if overlap and len(overlap) >= max(1, min(len(want), len(have)) - 0):
                if len(overlap) / max(len(want), len(have)) >= 0.6:
                    return qid
        return None

    def add_quest(self, title: str, priority: int = 5, notes: str = "",
                  depends_on: Optional[list] = None, qid: Optional[str] = None,
                  status: str = "active", npc: Optional[str] = None,
                  next_step: str = "", where: str = "", who: str = "") -> str:
        # Merge into a near-duplicate open quest if one exists (unless an
        # explicit qid was given), so we don't accumulate redundant variants.
        if qid is None:
            sim = self._find_similar_quest(title)
            if sim is not None:
                qid = sim
        qid = qid or _slug(title)
        # Merge if it already exists (update in place).
        q = self.quests.get(qid, {"id": qid, "notes": ""})
        q["id"] = qid
        q["title"] = title or q.get("title", qid)
        q["priority"] = int(priority) if priority is not None else q.get("priority", 5)
        q["status"] = status or q.get("status", "active")
        if npc:
            q["npc"] = npc
        self._set_plan(q, next_step, where, who)
        if notes:
            q["notes"] = (q.get("notes", "") + ("\n" if q.get("notes") else "") + notes).strip()
        if depends_on is not None:
            q["depends_on"] = [d for d in depends_on if d]
        else:
            q.setdefault("depends_on", [])
        self.quests[qid] = q
        return qid

    def update_quest(self, qid: str, **fields: Any) -> bool:
        q = self.find_quest(qid)
        if q is None:
            # Unknown quest: create it so nothing is lost.
            q = self.quests[self.add_quest(fields.get("title") or qid, qid=_slug(qid))]
        if fields.get("next_step") and q.get("status") == "done" and not fields.get("status"):
            q["status"] = "active"          # there is more to do after all
        self._set_plan(q, fields.pop("next_step", ""), fields.pop("where", ""),
                       fields.pop("who", ""), fields.pop("why", ""))
        if fields.get("status") == "done" and q.get("status") != "done":
            self.summary_news.append(f"you finished \"{q.get('title')}\"")
            q.pop("next", None)
        for k, v in fields.items():
            if k == "notes" and v:
                q["notes"] = (q.get("notes", "") + ("\n" if q.get("notes") else "") + str(v)).strip()
            elif k == "priority" and v is not None:
                q["priority"] = int(v)
            elif k == "depends_on" and v is not None:
                q["depends_on"] = [d for d in v if d]
            elif k in ("status", "title") and v:
                q[k] = v
        return True

    def _set_plan(self, q: dict, next_step="", where="", who="", why="") -> None:
        """What to do next for a quest, where, and with whom. The step it
        replaces is kept, so the quest shows the way it has gone so far."""
        next_step = str(next_step or "").strip()
        if next_step and next_step != q.get("next"):
            if q.get("next"):
                q["steps"] = (q.get("steps") or [])[-11:] + [q["next"]]
            q["next"] = next_step[:200]
            # A new step is somewhere else, with someone else, unless told so.
            q.pop("where", None)
            q.pop("who", None)
            q.pop("why", None)
        for k, v in (("where", where), ("who", who), ("why", why)):
            if v:
                q[k] = (", ".join(map(str, v)) if isinstance(v, list) else str(v))[:200]

    def plan_line(self) -> str:
        """The quest being worked on, its next step and why: for the stream."""
        q = self.find_quest(self.current_quest) if self.current_quest else None
        if q is None or q.get("status") == "done":
            return ""
        out = q.get("title", "")
        if q.get("next"):
            out += ". Next: " + q["next"]
        if q.get("why"):
            out = out.rstrip(". ") + ". Why: " + q["why"]
        return out

    def find_quest(self, title: str) -> Optional[dict]:
        """A quest by id or title. Open ones first; a few words will do."""
        want = str(title or "").strip()
        if not want:
            return None
        if want in self.quests:
            return self.quests[want]
        slug = _slug(want)
        for q in self.quests.values():
            if _slug(q.get("title", "")) == slug:
                return q
        words = set(re.findall(r"[a-z0-9]{3,}", want.lower()))
        found = [q for q in self.quests.values() if words and words
                 <= set(re.findall(r"[a-z0-9]{3,}", q.get("title", "").lower()))]
        open_ = [q for q in found if q.get("status") != "done"]
        return (open_ or found or [None])[0]

    def quests_for_prompt(self) -> dict:
        """The quest being worked on in full; every other open one in a line."""
        cur = self.find_quest(self.current_quest) if self.current_quest else None
        if cur is not None and cur.get("status") == "done":
            cur = None
        out: dict = {}
        if cur is not None:
            c = {"title": cur.get("title"), "next": cur.get("next") or "(no next step noted)"}
            for k in ("where", "who", "why"):
                if cur.get(k):
                    c[k] = cur[k]
            if cur.get("notes"):
                c["notes"] = cur["notes"][-600:]
            if cur.get("steps"):
                c["steps_before"] = cur["steps"][-5:]
            out["current"] = c
        rest = sorted((q for q in self.quests.values()
                       if q.get("status") != "done" and q is not cur),
                      key=lambda q: q.get("priority", 5))
        out["other_open"] = [
            f"P{q.get('priority', 5)} {q.get('title')}"
            + (f" - next: {q['next']}" if q.get("next") else " - no next step noted")
            + (f" @ {q['where']}" if q.get("where") else "")
            + (f" with {q['who']}" if q.get("who") else "")
            for q in rest]
        out["finished"] = sum(1 for q in self.quests.values() if q.get("status") == "done")
        return out

    def _is_blocked(self, q: dict) -> bool:
        for dep in q.get("depends_on", []):
            d = self.quests.get(dep)
            if d and d.get("status") != "done":
                return True
        return False

    def deprioritize_matching_quest(self, goal_text: str) -> str:
        """Lower the priority of ALL open quests matching a recurring goal the
        agent keeps pursuing WITHOUT progress. The agent is stateless and picks
        per-turn, and it tends to spawn NEW near-duplicate quests for the same
        stuck situation, so we demote the whole matching cluster (not just one)
        and demote hard, letting futility push the fixation below productive
        quests. We don't delete (it owns its quests). Returns a summary string."""
        gt = (goal_text or "").lower()
        gwords = set(re.findall(r"[a-z]{4,}", gt))
        if not gwords:
            return ""
        demoted = []
        for q in self.quests.values():
            if q.get("status") == "done":
                continue
            tw = set(re.findall(r"[a-z]{4,}", (q.get("title", "") or "").lower()))
            if len(gwords & tw) >= 1:
                old = int(q.get("priority", 5))
                q["priority"] = min(9, max(old + 3, 7))   # push well down the list
                demoted.append(q.get("title", ""))
        return "; ".join(demoted[:4])

    def quest_view(self, max_open: int = 12) -> dict:
        """One priority-sorted list of open quests (priority 1 = highest). We do
        NOT partition into actionable/blocked - the agent decides what it can
        work on. Prerequisites are surfaced as info (depends_on + which are
        unmet) so the agent can reason about ordering itself. The full set is
        always kept on disk; only the display is capped."""
        active = [q for q in self.quests.values() if q.get("status") not in ("done",)]
        active.sort(key=lambda q: q.get("priority", 5))

        def brief(q: dict) -> dict:
            b = {"id": q["id"], "title": q.get("title"), "priority": q.get("priority", 5),
                 "status": q.get("status", "active")}
            for k in ("npc", "next", "where", "who", "steps"):
                if q.get(k):
                    b[k] = q[k]
            dep = q.get("depends_on") or []
            if dep:
                b["depends_on"] = dep
                # Which prerequisites are not yet done (info only, not a gate).
                unmet = [d for d in dep
                         if (self.quests.get(d) or {}).get("status") != "done"]
                if unmet:
                    b["prereqs_unmet"] = unmet
            if q.get("notes"):
                b["notes"] = q["notes"][-240:]
            return b

        done = [q for q in self.quests.values() if q.get("status") == "done"]
        return {
            # Single prioritized list; the agent chooses what to pursue.
            "open": [brief(q) for q in active[:max_open]],
            # So the agent can refer back to what it finished and not redo it.
            "recently_resolved": [q.get("title") for q in done[-6:]],
            "unresolved": len(active),
            "resolved": len(done),
        }

    def orientation_summary(self, max_len: int = 500) -> str:
        """A brief 'where you left off' seed built from durable memory, injected
        on load so the agent resumes with continuity (top open quests, a few
        known places, and the story-so-far gist) rather than re-discovering
        everything. Kept short to not bloat context."""
        parts = []
        active = sorted([q for q in self.quests.values() if q.get("status") != "done"],
                        key=lambda q: q.get("priority", 5))
        if active:
            top = "; ".join(f"{q.get('title')}(P{q.get('priority',5)})" for q in active[:4])
            parts.append("Your open goals: " + top + ".")
        if self.places:
            named = [p.get("name") for p in list(self.places.values())[:6] if p.get("name")]
            if named:
                parts.append("Known places: " + ", ".join(named) + ".")
        s = " ".join(parts).strip()
        return ("RESUMING - " + s)[:max_len] if s else ""

    def quest_summary(self, max_open: int = 10) -> dict:
        """COMPACT quest view for the always-on per-turn state: id/title/priority
        only, NO notes (notes bloated the context ~1000 tok/turn). The agent can
        pull full detail (notes, prereqs) on demand via the 'quests' tool."""
        active = [q for q in self.quests.values() if q.get("status") not in ("done",)]
        active.sort(key=lambda q: q.get("priority", 5))
        done_n = sum(1 for q in self.quests.values() if q.get("status") == "done")
        return {
            "open": [{"id": q["id"], "title": q.get("title"),
                      "priority": q.get("priority", 5),
                      **({"npc": q["npc"]} if q.get("npc") else {})}
                     for q in active[:max_open]],
            "unresolved": len(active),
            "resolved": done_n,
            "hint": "use the 'quests' tool for full details (notes/prereqs)",
        }

    def resolve_quest(self, qid: str) -> bool:
        """Mark a quest resolved (done). Accepts id or fuzzy title."""
        return self.update_quest(qid, status="done")

    def drop_quest(self, qid: str) -> bool:
        """REMOVE a quest entirely (for the LLM to consolidate duplicates or
        discard an obsolete goal). Distinct from resolve (which means completed).
        Accepts id or fuzzy title; returns True if one was removed."""
        q = self.find_quest(qid)
        key = next((k for k, v in self.quests.items() if v is q), None) if q else None
        if key is not None:
            del self.quests[key]
            return True
        return False

    def has_unresolved(self) -> bool:
        return any(q.get("status") != "done" for q in self.quests.values())

    # ----- human-readable summaries (for the inspector GUI) --------------
    def resolved_quests_list(self) -> list:
        """Finished quest titles (with the NPC, if any) as a list - for the GUI
        to show as distinct rows rather than one comma-separated line."""
        out = []
        for q in self.quests.values():
            if q.get("status") == "done":
                npc = f" [{q['npc']}]" if q.get("npc") else ""
                out.append(f"{q.get('title', '?')}{npc}")
        return out

    def finished_quests_detail(self, limit: int = 40) -> list:
        """Detailed FINISHED quests for the LLM to review on demand (via the
        quests tool with finished=true) - so it can see what it has ALREADY
        accomplished, avoid re-adding done goals, and curate its log. Each:
        {title, npc, notes}."""
        out = []
        for q in self.quests.values():
            if q.get("status") == "done":
                d = {"title": q.get("title", "?")}
                if q.get("npc"):
                    d["npc"] = q["npc"]
                if q.get("notes"):
                    d["notes"] = q["notes"][-160:]
                out.append(d)
        return out[-limit:]

    def quests_pretty(self) -> str:
        qv = self.quest_view(max_open=30)
        lines = [f"{qv.get('unresolved',0)} open  ({qv.get('resolved',0)} finished - see below)", ""]
        for q in qv.get("open", []):
            npc = f" [{q['npc']}]" if q.get("npc") else ""
            prereq = ""
            if q.get("prereqs_unmet"):
                prereq = "  (needs: " + ",".join(q["prereqs_unmet"]) + ")"
            lines.append(f"  P{q.get('priority',5)} {q['title']}{npc}{prereq}")
        # NOTE: completed quests are shown in the GUI's separate "Finished
        # quests" box (fed by resolved_quests_list), so we do NOT append a
        # "DONE:" line here - that would duplicate them in the Open-quests box.
        return "\n".join(lines)

    def npcs_pretty(self, nearby_names=None) -> str:
        lines = []
        near = set(n.lower() for n in (nearby_names or []))
        # Show nearby NPCs first, then the rest, with talk status + a note.
        items = list(self.npcs.items())
        items.sort(key=lambda kv: (kv[0].lower() not in near, -kv[1].get("times_talked", 0)))
        for name, r in items[:20]:
            tag = "*here* " if name.lower() in near else ""
            st = self.talk_status(name)
            note = (r.get("notes") or [""])[-1]
            note = (note[:60] + "...") if len(note) > 60 else note
            pos = r.get("last_pos")
            loc = f" @({pos[0]},{pos[1]})" if pos and pos[0] is not None else ""
            lines.append(f"{tag}{name} ({st}, x{r.get('times_talked',0)}){loc}: {note}")
        return "\n".join(lines) if lines else "(no NPCs met yet)"

    # Low-value lines not worth storing as NPC knowledge (greetings/closers and
    # generic look descriptions add noise and crowd out real clues).
    _FILLER = ("goodbye", "good day", "farewell", "hello", "greetings",
               "you see a", "you see an", "yes?", "what dost thou want")

    def note_npc(self, name: str, note: str = "") -> None:
        if not name:
            return
        rec = self.npcs.setdefault(name, {"name": name, "times_talked": 0, "notes": []})
        note = (note or "").strip()
        if not note:
            return
        # Dedup against ALL recent notes (not just the last one) so repeated
        # lines from re-talking don't pile up.
        if note in rec["notes"][-20:]:
            return
        rec["notes"].append(note[:300])
        rec["notes"] = rec["notes"][-20:]
        rec["noted_turn"] = self.turn_counter

    def npc_notes_view(self, limit_npcs: int = 12, notes_each: int = 6) -> list:
        """The agent's own notes on people, newest first (inspector panel)."""
        items = [(n, r) for n, r in self.npcs.items() if r.get("notes")]
        items.sort(key=lambda kv: -kv[1].get("noted_turn", 0))
        return [{"npc": n, "notes": r["notes"][-notes_each:], "total_notes": len(r["notes"])}
                for n, r in items[:limit_npcs]]

    def unasked(self, name: str) -> list:
        rec = self.npcs.get(name) or {}
        asked = {str(t).strip().lower() for t in rec.get("topics_asked", [])}
        return [t for t in rec.get("topics_offered", [])
                if str(t).strip().lower() not in asked and not self._is_reply(t)
                and str(t).strip().lower() != "bye"]

    def person_view(self, name: str) -> dict:
        """What you know of someone, in a few lines."""
        rec = self.npcs.get(name) or {}
        out: dict = {"name": name, "talked": rec.get("times_talked", 0)}
        if rec.get("notes"):
            out["my_notes"] = rec["notes"][-5:]
        if rec.get("times_talked"):
            un = self.unasked(name)
            if un:
                out["not_asked"] = un[-15:]
        return out

    def people_by_town(self) -> dict:
        """Everyone spoken to, under the town they were last seen in."""
        out: dict = {}
        for n, r in sorted(self.npcs.items()):
            if not r.get("times_talked") or n == n.lower() or n in self.party:
                continue
            pos = r.get("last_pos")
            town = (self.town_at(pos[0], pos[1]) if pos else "") or "elsewhere"
            out.setdefault(town, []).append(n)
        return {t: ", ".join(v) for t, v in sorted(out.items())}

    def consolidate_notes(self, name: str, text: str) -> bool:
        """Replace an NPC's notes with a cleaned/merged version the LLM wrote,
        so it can PRUNE duplicates and keep only what matters. Accepts a string
        (newline- or '; '-separated) or a list. Returns True if applied."""
        rec = self.npcs.get(name)
        if rec is None:
            # fuzzy match
            for nm, r in self.npcs.items():
                if nm.lower() == (name or "").lower():
                    rec, name = r, nm
                    break
        if rec is None:
            return False
        if isinstance(text, list):
            notes = [str(t).strip() for t in text if str(t).strip()]
        else:
            notes = [ln.strip() for ln in re.split(r"[\n;]", str(text)) if ln.strip()]
        rec["notes"] = notes[-20:]
        return True

    def mark_talked(self, name: str) -> None:
        if not name:
            return
        rec = self.npcs.setdefault(name, {"name": name, "times_talked": 0, "notes": []})
        rec["times_talked"] = rec.get("times_talked", 0) + 1
        # Per-progress-epoch counter (used to decide "talked enough for NOW").
        rec["talked_this_epoch"] = rec.get("talked_this_epoch", 0) + 1

    def unmark_talked(self, name: str) -> None:
        """Undo mark_talked for a talk that never opened a conversation."""
        rec = self.npcs.get(name)
        if rec:
            rec["times_talked"] = max(0, rec.get("times_talked", 0) - 1)
            rec["talked_this_epoch"] = max(0, rec.get("talked_this_epoch", 0) - 1)

    def times_talked(self, name: str) -> int:
        return self.npcs.get(name, {}).get("times_talked", 0)

    def see_npc(self, name: str, tx: int, ty: int) -> None:
        """Remember where we last saw an NPC, so a quest that involves them can
        be navigated to even after we walk away."""
        if not name:
            return
        rec = self.npcs.setdefault(name, {"name": name, "times_talked": 0, "notes": []})
        rec["last_pos"] = [int(tx), int(ty)]

    def npc_last_pos(self, name: str):
        return self.npcs.get(name, {}).get("last_pos")

    def forget_npc_pos(self, name: str) -> bool:
        """They weren't where we last saw them (people follow schedules):
        drop the stale spot so a goto by name doesn't keep sending us back
        there. Returns True if there was one to forget."""
        for key, rec in self.npcs.items():
            if key.lower() == (name or "").lower() and rec.get("last_pos"):
                rec.pop("last_pos", None)
                return True
        return False

    def talked_recently(self, name: str) -> int:
        """How many times we've talked to this NPC since the last meaningful
        progress. Resets when the world changes (quest/item/area), so NPCs
        become worth revisiting after you have accomplished something."""
        return self.npcs.get(name, {}).get("talked_this_epoch", 0)

    def reset_talk_gate(self) -> None:
        """Meaningful progress happened - allow revisiting ALL NPCs (they may
        now have new dialogue). This fully clears the per-epoch counter so even
        an NPC we spoke to many times becomes worth revisiting after the story
        advances (e.g. a companion who only joins once a quest is underway)."""
        for rec in self.npcs.values():
            rec["talked_this_epoch"] = 0

    def talk_status(self, name: str, exhausted_at: int = 5) -> str:
        """Classify how worthwhile talking to this NPC is right now:
        'new' (never talked), 'talked' (spoken to but may have more), or
        'exhausted' (asked enough - unlikely to offer new info).

        Two exhaustion signals:
          * epoch: asked `exhausted_at` times since the last meaningful progress
            (resets on progress, so NPCs become worth revisiting after you
            accomplish something).
          * hard cap: asked `hard_cap`+ times TOTAL. This does NOT reset - if
            you've hammered an NPC many times overall, they really are tapped
            out and progress resets shouldn't keep sending you back to them."""
        rec = self.npcs.get(name)
        if not rec or rec.get("times_talked", 0) == 0:
            return "new"
        # A kind of person, not a name ("shopkeeper", "townsman", "wounded
        # man"): once spoken to they go by their own name, so anyone still
        # shown by the kind is someone else you have not met.
        if name and name == name.lower():
            return "new"
        # Exhaustion is driven by talks SINCE the last meaningful progress
        # (the epoch counter), which resets on progress so an NPC becomes
        # worth revisiting after the story advances (e.g. a companion who only
        # joins once a quest is underway). We do NOT permanently blacklist an
        # NPC by lifetime talk count - that wrongly ignored recruits/quest NPCs
        # forever. The epoch gate alone stops tight re-talk loops.
        if rec.get("talked_this_epoch", 0) >= exhausted_at:
            return "exhausted"
        return "talked"

    def npc_view(self, names: Optional[list] = None, note_limit: int = 12) -> dict:
        """NPC notes for the prompt; if names given, only those, else all known.
        Each entry includes last_seen coords. note_limit caps how many recorded
        lines per NPC are included (lowered under context pressure)."""
        src = self.npcs
        if names:
            lname = {n.lower() for n in names}
            src = {k: v for k, v in self.npcs.items() if k.lower() in lname}
        out = {}
        for n, r in src.items():
            entry = {"times_talked": r.get("times_talked", 0),
                     "status": self.talk_status(n),
                     "notes": r.get("notes", [])[-note_limit:]}
            pos = r.get("last_pos")
            if pos and pos[0] is not None:
                # last_seen = tile where we most recently observed this NPC.
                entry["last_seen"] = {"tx": pos[0], "ty": pos[1]}
            out[n] = entry
        return out

    def _tidy_old_records(self, data: dict) -> None:
        """Older memory files kept every line people said three times over: in
        their transcript, as a "note", and in a journal. Keep the transcript;
        notes are what the agent wrote itself. Things overheard go to whoever
        said them, and things read to the topic they are kept under now."""
        for name, rec in self.npcs.items():
            said = {str(t.get("said", "")).replace("*", " ").strip()[:200]
                    for t in rec.get("transcript", [])}
            rec["notes"] = [n for n in rec.get("notes", [])
                            if not (n.startswith('"') or n.strip()[:200] in said
                                    or '"' in n)]
            for fld in ("topics_offered", "topics_asked"):
                if rec.get(fld):
                    rec[fld] = [t for t in rec[fld] if not self._is_reply(t)]
        for o in data.get("observations") or []:
            kind, text = o.get("kind"), str(o.get("text") or "")
            if kind == "heard" and ": " in text:
                who, _, what = text.partition(": ")
                self.note_overheard(who, what.strip('"'))
            elif kind in ("read", "examined"):
                self.note_read(text)

    def note_overheard(self, who: str, said: str) -> bool:
        """Something said aloud near you, kept with the person who said it."""
        rec = self.npcs.get(who)
        said = (said or "").strip().strip('"')
        if rec is None or not said:
            return False
        heard = rec.setdefault("overheard", [])
        if said in heard:
            return False
        heard.append(said[:200])
        rec["overheard"] = heard[-8:]
        return True

    READ_TOPIC = "Things I have read or looked at"

    def note_read(self, text: str, at: Optional[tuple] = None) -> None:
        """Something read or seen up close, in one topic that recall searches."""
        text = (text or "").strip()[:300]
        rec = self.topics.setdefault(
            _slug(self.READ_TOPIC), {"name": self.READ_TOPIC, "notes": [], "first_step": 0})
        if not text or any(n.get("note", "").startswith(text) for n in rec["notes"]):
            return
        if at and at[0] is not None:
            text += f" [near ({at[0]},{at[1]})]"
        rec["last_step"] = self.turn_counter
        rec["notes"] = rec["notes"][-99:] + [{"step": self.turn_counter, "note": text}]

    # ----- dialogue history (long window - story/clues live here) --------
    DIALOGUE_WINDOW = 30

    def record_npc_line(self, npc: str, said: str, during: Optional[str] = None) -> None:
        """What somebody said. A companion's word in a talk with somebody else
        (`during`) is kept with both: with the companion, and where it was said."""
        if not said:
            return
        if during:
            self._npc_transcript_add(during, {"said": f"({npc}, my companion:) {said}"})
            said = f"(to {during}) {said}"
        entry = {"npc": npc or "?", "said": said}
        if self.dialogue_history and self.dialogue_history[-1] == entry:
            return
        self.dialogue_history.append(entry)
        self.dialogue_history = self.dialogue_history[-self.DIALOGUE_WINDOW:]
        self.note_leads(npc, said)
        # Also append to the per-NPC full transcript (the dialogue TREE), which
        # persists across runs so the agent can recall exactly what each
        # character told it - including the Mayor's instructions.
        self._npc_transcript_add(npc, {"said": said})

    # ----- leads: who/where NPCs told us to go ---------------------------
    # The model heard "ask Christopher's son" and "speak with Gilberto" from
    # the Mayor, kept them in its notes, and never followed either - it went
    # back to re-take his quiz. Pull such pointers out of NPC speech and keep
    # them visible until they're done.
    _LEAD_NAME = (r"((?:[A-Z][a-z]+)(?:'s (?:son|daughter|wife|husband|father|"
                  r"mother|brother|sister|house|home|shop|office))?)")
    _LEAD_DESC = r"(?:, (?:the|a|my|his|her) ([a-z][\w ]{2,50}?)(?=[.,;:!?\"]|$| and ))?"
    _LEAD_PATTERNS = [
        (r"\b(?:speak|talk|speaking|talking|speakest|talkest)(?: with| to) "
         + _LEAD_NAME + _LEAD_DESC, "person"),
        (r"\bask " + _LEAD_NAME + _LEAD_DESC, "person"),
        (r"\b(?:find|seek out|seek|visit|look for|see) " + _LEAD_NAME + _LEAD_DESC, "person"),
        (r"\blook in the ([a-z]+)", "place"),
        # "That looks like the key to Father's chest" - where an item belongs
        # is a lead too (Spark said exactly this; the model never acted on it).
        (r"\bkey to (?:the |my |his |her |thy )?((?:[A-Za-z]+'s )?(?:chest|door|box|room|house|cell|gate))",
         "thing"),
    ]
    _LEAD_STOP = {"Avatar", "Thou", "Thee", "Thy", "I", "Yes", "No", "The", "A",
                  "Lord", "Lady", "Sir", "Milord", "Milady", "Father", "Mother",
                  "Him", "Her", "Them", "It", "Me", "Us", "Everyone", "Anyone"}
    LEAD_TTL = 150    # turns before an unresolved lead drops off

    def note_leads(self, npc: str, said: str) -> None:
        import re as _re
        for pat, kind in self._LEAD_PATTERNS:
            for m in _re.finditer(pat, said or ""):
                who = m.group(1).strip()
                if not who or (kind != "thing" and who.split("'")[0] in self._LEAD_STOP):
                    continue
                if (npc or "").lower() == who.lower() or self._lead_done(who, kind):
                    continue
                if any(l["who"].lower() == who.lower() for l in self.leads):
                    continue
                desc = (m.group(2) or "").strip() if m.lastindex and m.lastindex >= 2 else ""
                i = max(0, m.start() - 40)
                self.leads.append({"who": who, "kind": kind, "desc": desc,
                                   "from": npc or "?", "turn": self.turn_counter,
                                   "said": said[i:m.end() + 60].strip()})
        self.leads = self.leads[-12:]

    def note_opened(self, name: str) -> None:
        """A container/door was opened or unlocked - resolves 'key to X's chest'."""
        if name and name.lower() not in self.opened_things:
            self.opened_things.append(name.lower())
            self.opened_things = self.opened_things[-50:]

    def _lead_done(self, who: str, kind: str) -> bool:
        w = who.lower()
        if kind == "thing":
            # "the key to Father's chest" is done when a KEY unlocked one -
            # opening any old chest (a sextant and a gold bar across town)
            # wrongly closed it.
            noun = w.split()[-1]
            return any(o.startswith("unlocked ") and noun in o for o in self.opened_things)
        if kind == "place":
            return any(w in (r.get("name") or "").lower() for r in self.places.values())
        if "'s " in w:
            # "Christopher's son": no name to check. Done once we've talked to
            # someone who speaks of their father/mother (Spark: "Father was
            # the blacksmith"), i.e. probably the person meant.
            rel = w.split("'s ", 1)[1]
            inverse = {"son": ("father", "mother"), "daughter": ("father", "mother"),
                       "wife": ("husband",), "husband": ("wife",),
                       "father": ("my son", "my daughter"), "mother": ("my son", "my daughter"),
                       "brother": ("brother",), "sister": ("sister",)}.get(rel)
            if not inverse:
                return False
            for rec in self.npcs.values():
                if rec.get("times_talked", 0) <= 0:
                    continue
                said = " ".join(t.get("said", "") for t in rec.get("transcript", [])).lower()
                if any(word in said for word in inverse):
                    return True
            return False
        rec = next((r for k, r in self.npcs.items() if k.lower() == w), None)
        return bool(rec and rec.get("times_talked", 0) > 0)

    def open_leads(self, limit: int = 5) -> list:
        # Named leads expire after LEAD_TTL turns; "X's son"-style ones stay
        # until resolved (expiring the unnamed one is what lost "Christopher's
        # son" while the model was still hunting for him).
        self.leads = [l for l in self.leads
                      if not self._lead_done(l["who"], l["kind"])
                      and ("'s " in l["who"] or l["kind"] == "thing"
                           or self.turn_counter - l.get("turn", 0) <= self.LEAD_TTL)]
        out = []
        for l in self.leads[-limit:]:
            what = l["who"] + (f" ({l['desc']})" if l.get("desc") else "")
            out.append(f"{what} - {l['from']} said: \"...{l['said']}...\"")
        return out

    # ----- building directory --------------------------------------------
    # A person sees a town as streets and buildings and remembers "the house
    # by the west wall with a locked chest upstairs - the boy lives there".
    # The agent only had coordinates, so "find Christopher's house" or "find
    # Chantu" had nothing to search and it looped for hours.
    _SCENERY = {"fortress", "fence", "crenellations", "crossbeam", "garbage", "blood",
                "path", "open shutters", "closed shutters", "window", "lamp post",
                "post", "sign", "tree", "plant", "light source", "lit light source",
                "spent sconce", "lit sconce", "rug", "carpet", "curtain", "tapestry"}

    @staticmethod
    def _looks_like(contents: dict) -> str:
        names = " ".join(contents).lower()
        has = lambda *ws: sum(1 for w in ws if w in names)
        n_beds = sum(v for k, v in contents.items() if k.strip().lower() == "bed")
        if has("anvil", "bellows", "firepit", "forge", "sword blank"):
            return "smithy"
        if has("hay", "trough", "manger") >= 1 and has("horseshoe", "pitchfork", "hay") >= 1:
            return "stables"
        if has("altar", "pew", "shrine", "ankh"):
            return "temple"
        if has("portcullis", "gateway"):
            return "town gate"
        if has("sword", "mace", "buckler", "shield", "helm", "morning star", "armour") >= 2:
            return "weapons/armour shop"
        if has("potion", "bandage", "reagent") >= 1 and n_beds >= 2:
            return "healer's"
        if has("keg", "mug", "tankard", "plate", "sack of wheat") >= 1 and has("chair", "table") >= 1:
            return "tavern/inn"
        if has("crate", "sack", "barrel") and len(contents) <= 6:
            return "storehouse"
        if n_beds >= 1:
            return "home"
        return "building"

    @staticmethod
    def _no_building(contents, doors) -> bool:
        """A mountain (its box swallowed the house beside it, and it told what
        lies in a cave nobody had entered) or a giant game piece."""
        low = {str(k).strip().lower() for k in contents or {}}
        return ((contents or {}).get("mountain", 0) >= 5
                or (not doors and low == {"knight's bridge piece"}))

    def update_buildings(self, scan: list, turn: int) -> None:
        """Merge a bridge 'buildings' scan into the directory (same building =
        overlapping outline)."""
        for bid in [k for k, o in self.buildings.items() if self._no_building(o.get("contents"), o.get("doors"))]:
            del self.buildings[bid]
        for b in scan or []:
            w, h = b["x1"] - b["x0"] + 1, b["y1"] - b["y0"] + 1
            furnish = {k: v for k, v in (b.get("contents") or {}).items()
                       if k.strip().lower() not in self._SCENERY}
            if min(w, h) < 3:
                continue    # a sliver of awning/wall top
            if self._no_building(furnish, b.get("doors")):
                continue
            if not b.get("doors") and not furnish:
                continue    # town wall, not a building
            key = None
            for bid, r in self.buildings.items():
                ox = min(r["x1"], b["x1"]) - max(r["x0"], b["x0"]) + 1
                oy = min(r["y1"], b["y1"]) - max(r["y0"], b["y0"]) + 1
                if ox > 0 and oy > 0 and ox * oy >= 0.5 * min(r.get("area", w * h), b["area"]):
                    key = bid
                    break
            if key is None:
                key = f"B{max([int(k[1:]) for k in self.buildings if k[1:].isdigit()], default=0) + 1}"
                self.buildings[key] = {"id": key, "first_turn": turn, "visited": False,
                                       "seen": {}}
            r = self.buildings[key]
            r.update({"x0": b["x0"], "y0": b["y0"], "x1": b["x1"], "y1": b["y1"],
                      "area": b["area"], "doors": b.get("doors") or [],
                      "two_floors": bool(b.get("upper_floor") or b.get("stairs")),
                      "contents": furnish, "looks_like": self._looks_like(furnish),
                      "scan_turn": turn})
            if b["area"] < 0.55 * w * h:
                r["seen"] = {}

    def building_at(self, tx: int, ty: int):
        for r in self.buildings.values():
            w, h = r["x1"] - r["x0"] + 1, r["y1"] - r["y0"] + 1
            if r.get("area", w * h) < 0.55 * w * h:
                continue    # L-shaped walls/gatehouse: its box is mostly open ground
            if r["x0"] <= tx <= r["x1"] and r["y0"] <= ty <= r["y1"]:
                return r
        return None

    def note_building_presence(self, tx, ty, indoors: bool, people: list, hour) -> None:
        """We're standing in it (visited); who is in which building, when."""
        r = self.building_at(tx, ty) if indoors else None
        if r:
            r["visited"] = True
        if indoors:
            # One building is often on record twice with overlapping bounds
            # (the Paws tavern as B24 and B33): standing indoors inside a
            # record's box means you have been in it, whichever it is.
            for o in self.buildings.values():
                if o["x0"] <= tx <= o["x1"] and o["y0"] <= ty <= o["y1"]:
                    o["visited"] = True
        for p in people or []:
            b = self.building_at(p.get("tx", -99), p.get("ty", -99))
            if b and p.get("name"):
                hrs = b["seen"].setdefault(p["name"], [])
                if hour is not None and hour not in hrs:
                    hrs.append(hour)
                    del hrs[:-6]

    def building_target(self, r: dict, px: int, py: int):
        """Where to walk to enter it: its nearest door, else its middle."""
        if r.get("doors"):
            d = min(r["doors"], key=lambda d: abs(d[0] - px) + abs(d[1] - py))
            # Aim just INSIDE the door, not at the door: a walk to the door's
            # own tile stops on the doorstep with the door still shut ("as
            # close as you can get"), while a walk through it opens it.
            cx, cy = (r["x0"] + r["x1"]) // 2, (r["y0"] + r["y1"]) // 2
            sx, sy = (cx > d[0]) - (cx < d[0]), (cy > d[1]) - (cy < d[1])
            on_ns = d[1] in (r["y0"], r["y1"]) or abs(d[1] - cy) >= abs(d[0] - cx)
            return (d[0], d[1] + 2 * sy) if on_ns and sy else (d[0] + 2 * sx, d[1])
        return (r["x0"] + r["x1"]) // 2, (r["y0"] + r["y1"]) // 2

    def building_by_sign(self, name: str):
        """The building with this name on its sign: "the Blue Boar"."""
        def plain(s):
            return re.sub(r"^the ", "", str(s or "").strip().lower())
        want = plain(name)
        return next((r for r in self.buildings.values()
                     if len(want) > 2 and r.get("sign") and want == plain(r["sign"])), None)

    def usual_places(self, name: str) -> list:
        """Buildings someone has been seen in, and at what hours."""
        low, out = (name or "").lower(), []
        for r in self.buildings.values():
            hrs = sorted(next((h for w, h in r.get("seen", {}).items() if w.lower() == low), []))
            if not hrs:
                continue
            spans = []
            for h in hrs:
                if spans and h == spans[-1][1] + 1:
                    spans[-1][1] = h
                else:
                    spans.append([h, h])
            when = ", ".join(f"{a}h" if a == b else f"{a}-{b}h" for a, b in spans)
            out.append(f"{r['id']} {r.get('sign') or r.get('looks_like') or 'building'}: {when}")
        return out[:6]

    def building_for_person(self, name: str, hour=None):
        """The building we've most often seen this person in. With an hour:
        only one they were in about that time of day (people keep hours)."""
        low = (name or "").lower()
        if hour is not None:
            near = [(min(min(abs(h - hour), 24 - abs(h - hour)) for h in hrs), -len(hrs), r["id"], r)
                    for r in self.buildings.values()
                    for who, hrs in r.get("seen", {}).items() if who.lower() == low and hrs]
            near = sorted(n for n in near if n[0] <= 1)
            return near[0][3] if near else None
        best = None
        for r in self.buildings.values():
            for who, hrs in r.get("seen", {}).items():
                if who.lower() == low and (best is None or len(hrs) > best[0]):
                    best = (len(hrs), r)
        return best[1] if best else None

    _WILD = ("evergreen", "tree", "bush", "rock", "cattails", "water", "weeds",
             "grass", "mud", "stump", "log", "flower", "plant", "boulder", "mountain")

    def is_not_a_building(self, r: dict) -> bool:
        """A tree canopy or rock overhang also covers ground like a roof does:
        a small 'building' holding nothing but trees and rocks is scenery."""
        names = [str(k).strip().lower() for k in (r.get("contents") or {})]
        if r.get("visited") or r.get("seen"):
            return False
        small = min(r.get("x1", 0) - r.get("x0", 0), r.get("y1", 0) - r.get("y0", 0)) < 8
        wild = bool(names) and all(any(w in n for w in self._WILD) for n in names)
        return wild or (small and not names)

    def buildings_view(self, px: int, py: int, limit: int = 8) -> list:
        def dist(r):
            cx = min(max(px, r["x0"]), r["x1"])
            cy = min(max(py, r["y0"]), r["y1"])
            return max(abs(cx - px), abs(cy - py))
        out = []
        real = [r for r in self.buildings.values() if not self.is_not_a_building(r)]
        for r in sorted(real, key=dist)[:limit]:
            d = dist(r)
            cx, cy = (r["x0"] + r["x1"]) // 2, (r["y0"] + r["y1"]) // 2
            ns = "N" if cy < py - 2 else ("S" if cy > py + 2 else "")
            ew = "E" if cx > px + 2 else ("W" if cx < px - 2 else "")
            items = ", ".join(f"{k.strip()}" + (f" x{v}" if v > 1 else "")
                              for k, v in list(r.get("contents", {}).items())[:6])
            seen = "; ".join(f"{who} ({','.join(str(h) for h in hrs)}h)"
                             for who, hrs in [x for x in r.get("seen", {}).items()
                                              if x[0] not in self.party
                                              and x[0] != x[0].lower()][:5])
            out.append(
                f"{r['id']}: "
                + (f"\"{r['sign']}\" (its sign; looks like a {r['looks_like']})"
                   if r.get("sign") else f"{r['looks_like']}")
                + f" at ({r['x0']}-{r['x1']},{r['y0']}-{r['y1']})"
                + (" - all around you" if d == 0 else f", {d} tiles {ns + ew or 'here'}")
                + (", 2 floors" if r.get("two_floors") else "")
                + (f"; has: {items}" if items else "")
                + (f"; people seen inside: {seen}" if seen else "")
                + ("" if r.get("visited") else "; NOT entered yet"))
        return out

    # ----- per-NPC dialogue tree (persistent, retrievable via recall) ----
    def _npc_rec(self, npc: str) -> dict:
        return self.npcs.setdefault(
            npc or "?", {"name": npc or "?", "times_talked": 0, "notes": []})

    def _npc_transcript_add(self, npc: str, entry: dict) -> None:
        if not npc or npc == "?":
            return
        rec = self._npc_rec(npc)
        tr = rec.setdefault("transcript", [])
        # Dedup consecutive identical spoken lines (the game repeats the current
        # line across turns until a choice is picked).
        if entry.get("said") and tr and tr[-1].get("said") == entry["said"]:
            return
        tr.append(entry)
        rec["transcript"] = tr[-80:]    # keep a generous per-NPC history

    def record_npc_choices(self, npc: str, choices: list) -> None:
        """Record the answer TOPICS the game offered with this NPC (the tree
        branches), so the agent knows what it can still ask and what it has
        covered. Accumulates the union of all topics ever seen for this NPC AND
        records the dialogue TREE: each distinct menu (set of options shown
        together) is a node; the option last picked is the edge that led here.
        This distinguishes top-level topics from SUBTOPICS that only appear
        after choosing a parent."""
        if not npc or npc == "?" or not choices:
            return
        rec = self._npc_rec(npc)
        # Replies to a question (Yes/No, the lettered answers of a test) are not
        # topics: marked "asked", they looked like something already covered.
        for fld in ("topics_offered", "topics_asked"):
            if rec.get(fld):
                rec[fld] = [t for t in rec[fld] if not self._is_reply(t)]
        # Only a menu you can say goodbye from lists topics. Without one it is a
        # question ("What wouldst thou like to buy?": nothing, mutton, beef...).
        if not any(str(c).strip().lower() in ("bye", "goodbye", "farewell", "leave")
                   for c in choices):
            rec["_cur_menu_sig"] = None
            return
        choices = [c for c in choices if not self._is_reply(c)]
        # Flat union (kept for back-compat / quick 'ever seen' checks).
        seen = rec.setdefault("topics_offered", [])
        for c in choices:
            c = str(c).strip()
            if c and c not in seen:
                seen.append(c)
        rec["topics_offered"] = seen[-60:]
        # TREE: key each menu node by its sorted option set. Record the parent
        # topic that led here (the last topic asked this conversation).
        opts = [str(c).strip() for c in choices if str(c).strip()]
        if opts:
            tree = rec.setdefault("topic_tree", {})
            sig = "|".join(sorted(o.lower() for o in opts))
            node = tree.setdefault(sig, {"options": opts, "asked": [],
                                         "parent": rec.get("_cur_parent", "(start)")})
            # Refresh option list (menus can vary slightly) and remember this is
            # the node we are currently AT, for choice-taken to mark within.
            node["options"] = opts
            rec["_cur_menu_sig"] = sig

    @staticmethod
    def _is_reply(text) -> bool:
        """A reply to a question, rather than a topic to ask about."""
        return bool(re.match(r"(yes|no|o|\d+|[a-e]: .*)$", str(text).strip(), re.I))

    def record_npc_choice_taken(self, npc: str, topic: str) -> None:
        """Record that the agent asked this topic (a branch it explored). Marks
        it asked within the CURRENT menu node and sets it as the parent for the
        next menu (so subtopics are nested under it)."""
        if not npc or npc == "?" or not topic:
            return
        rec = self._npc_rec(npc)
        asked = rec.setdefault("topics_asked", [])
        topic = str(topic).strip()
        if self._is_reply(topic) or rec.get("_cur_menu_sig") is None:
            self._npc_transcript_add(npc, {"me": topic})
            return
        if topic and topic not in asked:
            asked.append(topic)
        rec["topics_asked"] = asked[-60:]
        # Mark asked within the current tree node, and set parent for next menu.
        sig = rec.get("_cur_menu_sig")
        tree = rec.get("topic_tree", {})
        if sig and sig in tree:
            na = tree[sig].setdefault("asked", [])
            if topic not in na:
                na.append(topic)
        rec["_cur_parent"] = topic
        self._npc_transcript_add(npc, {"me": topic})

    # ----- shared topic knowledge base -----------------------------------
    _GENERIC_TOPICS = {
        "name", "job", "bye", "goodbye", "yes", "no", "leave", "farewell",
        "hello", "thanks", "thank you", "nothing", "who", "what", "why", "how",
    }

    def add_topic(self, name: str, note: str = "", step: int = 0) -> str:
        """LLM-AUTHORED topic. The model creates topics and attaches its own
        notes/insights, so the topic list reflects the agent's evolving
        understanding over time (not a mechanical copy of game dialogue). Each
        note is timestamped by step so you can watch its thinking develop.
        Returns the topic key."""
        step = self.turn_counter
        name = (name or "").strip()
        if not name:
            return ""
        key = _slug(name)
        if not key:
            return ""
        rec = self.topics.setdefault(
            key, {"name": name, "notes": [], "first_step": step})
        rec["last_step"] = step
        note = (note or "").strip()
        if note:
            entry = {"step": int(step), "note": note[:400]}
            # Dedup against the most recent note.
            if not rec["notes"] or rec["notes"][-1].get("note") != entry["note"]:
                rec["notes"].append(entry)
                rec["notes"] = rec["notes"][-40:]
        return key

    def recall_topic(self, subject: str) -> dict:
        """Everything the LLM has recorded about a topic - all its notes over
        time (its evolving understanding)."""
        if not subject:
            return {"name": subject, "known": False}
        key = _slug(subject)
        rec = self.topics.get(key)
        if rec is None:
            low = subject.lower()
            for v in self.topics.values():
                if low in v.get("name", "").lower():
                    rec = v
                    break
        if rec is None:
            return {"name": subject, "known": False}
        return {"name": rec.get("name", subject), "known": True,
                "notes": rec.get("notes", [])[-20:]}

    def topics_view(self, limit: int = 16) -> list:
        """The agent's own topics, newest first, each with its latest note."""
        recs = sorted((r for r in self.topics.values() if r.get("name") != self.READ_TOPIC),
                      key=lambda r: -r.get("last_step", 0))
        out = []
        for r in recs[:limit]:
            notes = r.get("notes") or []
            last = notes[-1].get("note", "") if notes else ""
            more = f" (+{len(notes) - 1} more)" if len(notes) > 1 else ""
            out.append(f"{r.get('name')}: {last[:160]}{'...' if len(last) > 160 else ''}{more}")
        return out

    def recall(self, subject: str) -> dict:
        """Everything in memory about a person, place, thing or subject: the
        person's record, your notes, your quests, and who has spoken of it."""
        want = str(subject or "").strip()
        low = want.lower()
        if not low:
            return {"about": want, "known": False}
        out: dict = {"about": want}
        name = next((n for n in self.npcs if n.lower() == low), None)
        if name is None:
            name = next((n for n, r in self.npcs.items()
                         if r.get("times_talked") and re.search(r"\b" + re.escape(low), n.lower())),
                        None)
        if name is not None:
            rec = self.npcs[name]
            who = self.person_view(name)
            pos = rec.get("last_pos")
            if pos:
                town = self.town_at(pos[0], pos[1])
                who["last_seen"] = f"({pos[0]},{pos[1]})" + (f" in {town}" if town else "")
            usual = self.usual_places(name)
            if usual:
                who["usually_at"] = usual
            if rec.get("overheard"):
                who["overheard"] = rec["overheard"]
            talk, asked = [], None
            for t in rec.get("transcript", []):
                if t.get("me"):
                    asked = t["me"]
                elif t.get("said"):
                    line = (f"[{asked}] " if asked else "") + t["said"].strip(" *")
                    asked = None
                    if line not in talk:
                        talk.append(line)
            if talk:
                who["told_me"] = talk[-40:]
            out["person"] = who
        # "jewel" is also in "jeweller" and "jewelry"; "ink" is not in "inkling".
        pat = re.compile(r"\b" + re.escape(low) + (r"" if len(low) >= 4 and name is None
                                                    else r"(?:s|'s)?\b"), re.I)
        notes = []
        for r in self.topics.values():
            hit = pat.search(r.get("name", ""))
            for n in r.get("notes", []):
                if hit or pat.search(n.get("note", "")):
                    notes.append(f"{r.get('name')}: {n.get('note')}")
        if notes:
            out["my_notes"] = notes[-15:]
        quests = [f"{q.get('title')} ({q.get('status')})" + (f" - next: {q['next']}" if q.get("next") else "")
                  for q in self.quests.values()
                  if pat.search(" ".join(str(q.get(k) or "") for k in
                                         ("title", "notes", "next", "where", "who")))]
        if quests:
            out["quests"] = quests
        said = []
        for n, r in self.npcs.items():
            if n == name:
                continue
            for t in r.get("transcript", []):
                line = str(t.get("said") or "")
                if pat.search(line):
                    # The sentence that names it and the one after, which often
                    # says the rest ("It left this morning. It was bound for ...").
                    sents = re.split(r"(?<=[.!?])\s+", line)
                    keep = {j for i, x in enumerate(sents) if pat.search(x) for j in (i, i + 1)}
                    said.append(f"{n}: {' '.join(x for i, x in enumerate(sents) if i in keep)[:300]}")
            said += [f"my note on {n}: {x}" for x in r.get("notes", []) if pat.search(x)]
        said = list(dict.fromkeys(said))
        if said:
            out["spoken_of_by_others"] = said[:25]
            if len(said) > 25:
                out["and_more"] = len(said) - 25
        place = next((r for r in self.places.values() if r.get("name", "").lower() == low), None)
        if place:
            out["place"] = {k: place[k] for k in ("name", "kind", "tx", "ty", "note") if k in place}
        homes = [f"{r['id']} ({r.get('looks_like', 'building')}) at "
                 f"({(r['x0'] + r['x1']) // 2},{(r['y0'] + r['y1']) // 2})"
                 for r in self.buildings.values()
                 if pat.search(str(r.get("looks_like") or "") + " " + str(r.get("name") or ""))]
        if homes:
            out["buildings"] = homes[:6]
        out["known"] = len(out) > 1
        return out

    def topics_pretty(self, limit: int = 20) -> str:
        recs = sorted(self.topics.values(), key=lambda r: -r.get("last_step", 0))
        if not recs:
            return "(no topics yet)"
        lines = []
        for r in recs[:limit]:
            last = (r.get("notes") or [{}])[-1].get("note", "")
            last = (last[:60] + "...") if len(last) > 60 else last
            lines.append(f"  {r.get('name')} ({len(r.get('notes', []))}): {last}")
        return "\n".join(lines)

    def topics_tree_data(self, limit: int = 40) -> list:
        """Structured topic data for the GUI tree: each topic with its
        timestamped LLM notes (most-recently-updated topics first)."""
        recs = sorted(self.topics.values(),
                      key=lambda r: -r.get("last_step", 0))
        out = []
        for r in recs[:limit]:
            out.append({"name": r.get("name", "?"),
                        "notes": r.get("notes", [])[-40:]})
        return out

    def npcs_tree_data(self, limit: int = 40) -> list:
        """Structured per-character data for the GUI tree: transcript, topics
        asked/unasked, notes. Most-talked-to first."""
        recs = sorted(self.npcs.values(),
                      key=lambda r: -r.get("times_talked", 0))
        out = []
        for r in recs[:limit]:
            offered = r.get("topics_offered", [])
            _asked_n = {str(a).strip().lower() for a in r.get("topics_asked", [])}
            out.append({
                "name": r.get("name", "?"),
                "times_talked": r.get("times_talked", 0),
                "transcript": r.get("transcript", [])[-40:],
                "topics_asked": r.get("topics_asked", []),
                "topics_unasked": [t for t in offered
                                   if str(t).strip().lower() not in _asked_n],
                "notes": r.get("notes", []),
            })
        return out

    def recall_npc(self, npc: str) -> dict:
        """Full retrievable record of a character: everything they said (their
        transcript), the topics offered, and which topics we already asked.
        Fuzzy-matches the name so 'mayor' finds 'Finnigan' if noted, etc."""
        rec = self.npcs.get(npc)
        if rec is None:
            low = (npc or "").lower()
            # 1) name substring match
            for k, v in self.npcs.items():
                if low and low in k.lower():
                    rec = v
                    break
            # 2) match against what they said / notes (e.g. "mayor" -> Finnigan
            #    who said "I am the Mayor"), so titles/roles resolve too.
            # Only lines where they describe THEMSELVES - matching anything
            # they said made "Christopher's son" resolve to Finnigan (who only
            # mentioned him), and the model re-read the Mayor's transcript as
            # "the son's" record for 100+ turns.
            if rec is None and low:
                import re as _re
                _selfpat = _re.compile(
                    r"\b(?:i am|i'm|my name is|i am called|i have always been "
                    r"called|i work as|i am the)\b[^.!?\"]{0,40}?"
                    + _re.escape(low))
                for v in self.npcs.values():
                    lines = [t.get("said", "") for t in v.get("transcript", [])]
                    lines += [str(n) for n in v.get("notes", [])]
                    if any(_selfpat.search(l.lower()) for l in lines):
                        rec = v
                        break
        if rec is None:
            return {"name": npc, "known": False}
        offered = rec.get("topics_offered", [])
        _asked_norm = {str(a).strip().lower() for a in rec.get("topics_asked", [])}
        return {
            "name": rec.get("name", npc),
            "known": True,
            "times_talked": rec.get("times_talked", 0),
            "transcript": rec.get("transcript", [])[-60:],
            "topics_asked": rec.get("topics_asked", []),
            "topics_unasked": [t for t in offered
                               if str(t).strip().lower() not in _asked_norm],
            # Tree view: topics grouped by menu node (parent -> open/asked), so
            # SUBTOPICS are shown under the parent you must ask to reach them.
            "dialogue_tree": self.topic_tree_view(rec.get("name", npc)),
            "notes": rec.get("notes", [])[-20:],
        }

    def begin_npc_conversation(self, npc: str) -> None:
        """Call when a NEW conversation starts so the dialogue-tree pointer
        resets to the top (the first menu is a root, not nested under whatever
        topic was last picked in a PRIOR conversation)."""
        if not npc or npc == "?":
            return
        rec = self._npc_rec(npc)
        rec["_cur_parent"] = "(start)"
        rec.pop("_cur_menu_sig", None)

    def topic_tree_view(self, npc: str) -> list:
        """The dialogue as a TREE grouped by menu node: each node lists its
        parent topic (what you picked to get here), and its options split into
        asked vs still-open. This reflects that topics have SUBTOPICS - an
        option is only 'available to ask' at its own menu, reached via its
        parent. Returns [] if no tree recorded yet."""
        rec = self.npcs.get(npc)
        if not rec:
            return []
        tree = rec.get("topic_tree", {})
        out = []
        for _sig, node in tree.items():
            opts = node.get("options", [])
            asked_n = {str(a).strip().lower() for a in node.get("asked", [])}
            open_here = [o for o in opts
                         if str(o).strip().lower() not in asked_n
                         and str(o).strip().lower() not in self._GENERIC_TOPICS]
            out.append({
                "reached_by_asking": node.get("parent", "(start)"),
                "open_here": open_here,
                "already_asked_here": node.get("asked", []),
            })
        # Nodes with open topics first (most actionable).
        out.sort(key=lambda n: -len(n["open_here"]))
        return out

    def record_my_reply(self, text: str) -> None:
        if not text:
            return
        self.dialogue_history.append({"me": text})
        self.dialogue_history = self.dialogue_history[-self.DIALOGUE_WINDOW:]

    def dialogue_view(self, limit: int = 30) -> list:
        return self.dialogue_history[-limit:]

    # ----- action history (temporal memory - one entry per action) -------
    # Wide window: this is the agent's TEMPORAL MEMORY of what it has been
    # doing. We have lots of context to spare (~35-40% used), so keep a LONG
    # horizon (150 entries) + a turn number + the quest per entry, so the agent
    # can see even LONG-PERIOD loops (e.g. cycling the same witnesses over dozens
    # of turns) and switch strategy itself. Widened to 600 (from 300) because
    # runs plateau at ~55-60% context - the action log is the agent's primary
    # loop-perception memory, so more of it is high value. Movement collapse
    # keeps this compact (repeated moves fold into one counted line), so 600
    # RAW entries render as far fewer lines.
    ACTION_WINDOW = 600

    def note_clock(self, now: int) -> str:
        """Date what was just logged by the game's clock (in minutes). When the
        clock has gone back, an older save was loaded: what was logged after it
        never happened. Take it out, and leave one line saying so. Returns it."""
        log = [e for e in self.action_history if isinstance(e, dict)]
        marks = [e["clock"] for e in log if "clock" in e]
        line = ""
        if marks and now < max(marks) - 1:
            first = next(i for i, e in enumerate(self.action_history)
                         if isinstance(e, dict) and e.get("clock", -1) > now)
            undone = self.action_history[first:]
            worst = [e["text"] for e in undone if isinstance(e, dict)
                     and ("KILLED" in e.get("text", "") or "KNOCKED OUT" in e.get("text", ""))]
            line = (f"an earlier save was loaded: the {len(undone)} things you did after it are undone"
                    + (" - you had gone back because: " + "; ".join(worst[-3:]) if worst else ""))
            self.action_history = self.action_history[:first]
            self.action_history.append({"turn": self.turn_counter, "quest": self.current_quest,
                                        "text": line, "clock": now})
        for e in reversed(self.action_history):
            if isinstance(e, dict) and "clock" in e:
                break
            if isinstance(e, dict):
                e["clock"] = now
        return line

    def record_action(self, text: str, turn: int = -1, reason: str = "") -> None:
        if not text:
            return
        if turn < 0:
            turn = getattr(self, "current_turn", 0)
        # Suppress consecutive exact duplicates and consecutive low-value filler
        # so the log keeps MEANINGFUL outcomes visible.
        _low = ("looked around", "examined", "waited")
        if self.action_history:
            prev = self.action_history[-1]
            prev_text = prev.get("text", "") if isinstance(prev, dict) else str(prev)
            if prev_text == text:
                return
            if (any(text.startswith(w) for w in _low)
                    and any(prev_text.startswith(w) for w in _low)):
                return
        _e = {"turn": int(turn), "quest": self.current_quest, "text": text}
        _r = (reason or "").strip()
        if _r and not _r.startswith("(guard"):   # skip guard-generated pseudo-reasons
            _e["reason"] = _r[:80]
        self.action_history.append(_e)
        self.action_history = self.action_history[-self.ACTION_WINDOW:]

    def action_digest(self, shown_limit: int) -> str:
        """Compress the action-log entries OLDER than the shown window into a
        compact FACTUAL digest, so continuity survives when raw turns scroll off
        (or age past what we display). Deterministic - counts + notable events,
        no LLM call, no narrative invention. Complements the LLM's plot_summary
        (which is its own story) with a ground-truth 'earlier this session'.
        Returns '' if nothing has scrolled off yet."""
        hist = [e for e in self.action_history if isinstance(e, dict)]
        if len(hist) <= shown_limit:
            return ""
        older = hist[:-shown_limit] if shown_limit > 0 else hist
        if not older:
            return ""
        import re
        _ANIMALS = ("cat", "dog", "horse", "sheep", "cow", "rat", "bat", "fox",
                    "chicken", "pig", "bird")
        places, people, took, opened, read_it = set(), set(), set(), set(), set()
        n_moves = 0
        for e in older:
            t = (e.get("text") or "")
            tl = t.lower()
            if "hungrier" in tl or "gold " in tl or "hp " in tl:
                continue   # stat-change bookkeeping, not an action of note
            if tl.startswith(("- you walked", "bumped a wall")) or "walked toward" in tl:
                n_moves += 1
            m = re.search(r"->\s*got (.+?)(?:\s*\(|$)", t)
            if m:
                took.add(m.group(1).strip()[:24])
            if t.startswith("talk") or "conversed" in tl:
                m = re.search(r"talk(?:ed)?\s+(?:to\s+)?([A-Za-z][\w']{1,20})", t)
                if m and m.group(1).strip().lower() not in _ANIMALS:
                    people.add(m.group(1).strip()[:20])
            m = re.search(r"opened (?:the )?([a-z][\w ]{1,20})", tl)
            if m:
                opened.add(m.group(1).strip()[:20])
            m = re.search(r"reads: \"([^\"]{0,40})", t)
            if m:
                read_it.add(m.group(1).strip())
        parts = [f"Earlier this session ({len(older)} older turns, condensed):"]
        if took:
            parts.append("  took: " + ", ".join(sorted(took)[:12]))
        if opened:
            parts.append("  opened: " + ", ".join(sorted(opened)[:10]))
        if read_it:
            parts.append("  read: " + "; ".join(list(read_it)[:4]))
        if people:
            parts.append("  talked to: " + ", ".join(sorted(people)[:12]))
        if n_moves:
            parts.append(f"  (+{n_moves} movement/exploration turns)")
        return "\n".join(parts) if len(parts) > 1 else ""

    def action_view(self, limit: int = 30) -> list:
        """The last things you did, one line each. A run of walking, or of
        topics asked, is one line however many turns it took."""
        out: list = []
        quest = None
        run: dict = {}

        def flush():
            if run.get("walk"):
                w, n = run["walk"], run["n"]
                legs = f" in {n} legs" if n > 1 else ""
                via = [x for x in dict.fromkeys(w[:-1]) if not x.startswith("(") and x != w[-1]]
                out.append(f"- walked to {w[-1]}{legs}"
                           + (f", by way of {', '.join(via[-3:])}" if via else "")
                           + ("" if run["moved"] else " - but did not get anywhere"))
            elif run.get("asked"):
                out.append("- asked/answered: " + "; ".join(run["asked"]))
            run.clear()

        for e in self.action_history[-limit * 12:]:
            if not isinstance(e, dict):
                continue
            text = str(e.get("text") or "")
            if e.get("kind") in ("move", "wander"):
                if not run.get("walk"):
                    flush()
                    run.update(walk=[], n=0, moved=False)
                run["walk"].append(str(e.get("target") or "?"))
                run["n"] += e.get("count", 1)
                run["moved"] = run["moved"] or bool(e.get("progressed"))
                continue
            if text.startswith("answered: "):
                if not run.get("asked"):
                    flush()
                    run["asked"] = []
                run["asked"].append(text[10:].strip('"'))
                continue
            if "(got hungrier)" in text or text.startswith(("waited", "looked around")):
                continue
            flush()
            q = e.get("quest")
            if q and q != quest:
                out.append(f">>> working on: {q}")
                quest = q
            out.append(f"- {text}" + (f" (why: {e['reason']})" if e.get("reason") else ""))
        flush()
        return out[-limit:]

    def set_current_quest(self, title: str) -> None:
        """The agent declares which quest it is currently working on (via the
        set_current_quest tool). Surfaced as 'Current quest' and tagged onto
        each action-log entry so quest switches are visible over time."""
        self.current_quest = (title or "").strip()[:80] or None

    def record_move(self, target: str, turn: int = -1, moved: bool = True,
                    reason: str = "") -> None:
        """Record a movement (goto/move) toward a target, COLLAPSING a run of
        moves toward the SAME target into one line with a COUNT and turn span,
        e.g. '[T88-T130] goto stairs x22 (no progress)'. This makes a movement
        LOOP visible and quantified in the action log WITHOUT flooding it with a
        line per step - so the agent can reason 'I've tried this 22 times, stop'."""
        if turn < 0:
            turn = getattr(self, "current_turn", 0)
        target = (target or "somewhere").strip()[:40]
        _r = (reason or "").strip()
        if _r.startswith("(guard"):
            _r = ""
        # Parse a coordinate target "(x,y)" so we can collapse a RUN of nearby
        # coordinate gotos (aimless wandering in a small area) into one summary,
        # rather than one log line per scattered tile. NAMED targets (stables,
        # Finnigan) are meaningful and stay distinct - only coordinate wandering
        # is consolidated.
        import re as _re
        _m = _re.match(r"\(?\s*(\d+)\s*,\s*(\d+)\s*\)?$", target)
        _cxy = (int(_m.group(1)), int(_m.group(2))) if _m else None
        last = self.action_history[-1] if self.action_history else None
        # Extend a same-NAMED-target movement run in progress.
        if (isinstance(last, dict) and last.get("kind") == "move"
                and last.get("target") == target):
            last["count"] = last.get("count", 1) + 1
            last["turn_to"] = int(turn)
            last["progressed"] = last.get("progressed") or moved
            last["text"] = self._fmt_move(last)
            return
        # Extend a COORDINATE-WANDER run: consecutive coordinate gotos whose
        # tiles all fall within a small (~12-tile) bounding box = circling one
        # area. Track the box and count instead of listing every tile.
        if (_cxy and isinstance(last, dict) and last.get("kind") == "wander"):
            bx0, by0, bx1, by1 = last["box"]
            nbx0, nby0 = min(bx0, _cxy[0]), min(by0, _cxy[1])
            nbx1, nby1 = max(bx1, _cxy[0]), max(by1, _cxy[1])
            if (nbx1 - nbx0) <= 12 and (nby1 - nby0) <= 12:
                last["box"] = (nbx0, nby0, nbx1, nby1)
                last["count"] = last.get("count", 1) + 1
                last["turn_to"] = int(turn)
                last["progressed"] = last.get("progressed") or moved
                last["text"] = self._fmt_move(last)
                return
        if _cxy:
            entry = {"turn": int(turn), "turn_to": int(turn), "quest": self.current_quest,
                     "kind": "wander", "box": (_cxy[0], _cxy[1], _cxy[0], _cxy[1]),
                     "target": target, "count": 1, "progressed": moved}
            entry["text"] = self._fmt_move(entry)
            self.action_history.append(entry)
            self.action_history = self.action_history[-self.ACTION_WINDOW:]
            return
        entry = {"turn": int(turn), "turn_to": int(turn), "quest": self.current_quest,
                 "kind": "move", "target": target, "count": 1, "progressed": moved}
        if _r:
            entry["reason"] = _r[:80]
        entry["text"] = self._fmt_move(entry)
        self.action_history.append(entry)
        self.action_history = self.action_history[-self.ACTION_WINDOW:]

    @staticmethod
    def _fmt_move(e: dict) -> str:
        # Prose narrative. A 'wander' entry summarizes a run of nearby
        # coordinate gotos as circling an area (the individual tiles carry no
        # useful signal - only 'you've been circling here N turns' does).
        if e.get("kind") == "wander":
            bx0, by0, bx1, by1 = e.get("box", (0, 0, 0, 0))
            cx, cy = (bx0 + bx1) // 2, (by0 + by1) // 2
            n = e.get("count", 1)
            if n <= 1:
                return f"- you walked toward ({cx},{cy})"
            prog = "" if e.get("progressed") else " making little progress" + (
                " (you're circling - try a NEW direction or a named destination)"
                if KnowledgeBase.ADVICE else "")
            return f"- you wandered around ({cx},{cy}) for {n} turns{prog}"
        # Prose narrative (not "[T##] move toward ..."): a machine-y log line
        # invited the model to echo it back verbatim as output. Keep the count
        # and the no-progress signal, phrased as memory.
        n = e.get("count", 1)
        tgt = e.get("target")
        if n > 1:
            times = f" {n} times" if n > 2 else " twice"
            if not e.get("progressed"):
                return f"- you tried to walk to {tgt}{times} but made NO progress (blocked/looping - stop and try something else)"
            return f"- you walked toward {tgt}{times}"
        prog = " but were blocked (no progress)" if not e.get("progressed") else ""
        return f"- you walked toward {tgt}{prog}"

    # ----- hint history (operator guidance - persistent, high value) -----
    def record_hint(self, text: str, step: int = 0) -> None:
        """Record an operator hint permanently. Deduped against the immediately
        previous hint so a hint held 'active' for several turns is stored once."""
        text = (text or "").strip()
        if not text:
            return
        if self.hints and self.hints[-1].get("text") == text:
            return
        self.hints.append({"step": int(step), "text": text[:300]})
        # Keep a generous archive; these are cheap and valuable.
        self.hints = self.hints[-100:]

    def recent_hints(self, limit: int = 5) -> list:
        """The most recent operator hints (newest last), for the prompt so the
        agent remembers steering it was given earlier - not just this turn."""
        return [h.get("text", "") for h in self.hints[-limit:]]

    def recent_hints_within(self, max_age_turns: int, now_turn: int,
                            limit: int = 5) -> list:
        """Operator hints given within the last `max_age_turns` turns (newest
        last, capped at `limit`). Ages OLD hints OUT of context so chat guidance
        does not accumulate forever - it scrolls out like the action log. A hint
        the agent turned into a QUEST persists in the quest log instead, so
        aging the hint text out here loses nothing durable."""
        out = []
        for h in self.hints:
            step = h.get("step", 0) or 0
            if now_turn - step <= max_age_turns:
                out.append(h.get("text", ""))
        return out[-limit:]

    def hints_pretty(self, limit: int = 12) -> str:
        if not self.hints:
            return "(no hints given yet)"
        return "\n".join(f"  @{h.get('step',0)}: {h.get('text','')}"
                         for h in self.hints[-limit:])

    # ----- observation memory (notable things seen / overheard) ----------
    # Words that make an on-screen object worth remembering as "seen" (general,
    # not tied to any puzzle). Doors/signs are already mapped as places.
    _NOTABLE_SEEN = (
        "body", "corpse", "chest", "key", "book", "scroll", "note", "letter",
        "gold", "gem", "ring", "sword", "shield", "armor", "potion", "wand",
        "lever", "switch", "grave", "coffin", "altar", "shrine", "cauldron",
        "skeleton", "blood", "trap", "locked", "magic", "rune",
        "jewel", "jewelry", "necklace", "amulet", "crown", "coin", "treasure",
        "deed", "medallion", "map", "reagent",
        # Distinctive scene features that make a ROOM/HOUSE memorable and worth
        # returning to (a talking parrot, a caged bird, etc.) - so the agent can
        # navigate back to "the house with the parrot".
        "parrot", "bird", "cage",
    )

    def is_notable_object(self, name: str) -> bool:
        low = (name or "").lower()
        return any(w in low for w in self._NOTABLE_SEEN)

    def reset_tool_stats(self) -> None:
        """Zero the tool-call counters for a NEW run. Durable memory (quests,
        notes, places, summary) is kept; only the per-run health metrics
        (turns, parse-fail, per-tool ok/err) start fresh so a run's error rates
        (e.g. 'open') reflect THIS run, not all history."""
        self.tool_stats = {"turns": 0, "parse_fail": 0, "tools": {}}
        # Per-run count of how often each GUARD intervention fired, so the
        # inspector can show which loops/failures the agent hits most and which
        # guards are doing the work. Reset per run like the other health metrics.
        self.guard_stats = {}

    def record_guard(self, name: str) -> None:
        """Count one guard intervention (categorized name). Guards are the
        driver's automatic corrections when the model loops, stalls, or emits
        an invalid/idle action; tallying them shows which are load-bearing."""
        if not name:
            return
        if not hasattr(self, "guard_stats"):
            self.guard_stats = {}
        self.guard_stats[name] = self.guard_stats.get(name, 0) + 1

    def guard_stats_data(self, top: int = 30) -> list:
        """Guard-firing counts for the GUI, most-fired first."""
        gs = getattr(self, "guard_stats", {}) or {}
        rows = sorted(gs.items(), key=lambda kv: -kv[1])[:top]
        return [{"guard": k, "count": v} for k, v in rows]

    def record_turn(self, parse_ok: bool) -> None:
        """Count one agent turn; note whether the model's reply parsed."""
        self.tool_stats["turns"] = self.tool_stats.get("turns", 0) + 1
        if not parse_ok:
            self.tool_stats["parse_fail"] = self.tool_stats.get("parse_fail", 0) + 1

    def record_tool(self, name: str, ok: Optional[bool]) -> None:
        """Count a tool/action invocation and its outcome (ok/err/unknown)."""
        if not name:
            name = "?"
        t = self.tool_stats.setdefault("tools", {})
        rec = t.setdefault(name, {"calls": 0, "ok": 0, "err": 0})
        rec["calls"] += 1
        if ok is True:
            rec["ok"] += 1
        elif ok is False:
            rec["err"] += 1

    # ----- durable lifetime activity (survives runs) ---------------------
    def record_activity(self, verb: str) -> None:
        """Tally a DURABLE lifetime count of a kind of action (search, pickup,
        take, open, talk, move, ...). Persists across runs so the agent can see
        whether it has EVER physically investigated the world (searched a
        container, picked something up) rather than only talking."""
        if not verb:
            return
        self.lifetime_activity[verb] = int(self.lifetime_activity.get(verb, 0)) + 1

    def activity_scorecard(self) -> dict:
        """Compact view of lifetime physical-investigation activity, for the
        always-on context. Highlights whether the agent has ever searched a
        container or picked up an item - the difference between guessing at
        quests and actually investigating."""
        la = self.lifetime_activity or {}
        looted = int(la.get("loot", 0))
        picked = int(la.get("pickup", 0)) + int(la.get("take", 0))
        opened = int(la.get("open", 0))
        read = int(la.get("read", 0))
        return {"containers looted (take-all)": looted,
                "items picked up / taken": picked,
                "containers/bodies opened": opened,
                "signs/books read": read,
                "talked to people": int(la.get("talk", 0))}

    def tool_stats_data(self, top: int = 20) -> dict:
        """Structured tool-call stats for the GUI (turns, parse-fail, per-tool
        rows) so it can render a proper table with its own controls."""
        ts = self.tool_stats
        turns = ts.get("turns", 0)
        pf = ts.get("parse_fail", 0)
        tools = ts.get("tools", {})
        rows = []
        for name, r in sorted(tools.items(), key=lambda kv: -kv[1].get("calls", 0))[:top]:
            c = r.get("calls", 0)
            ok = r.get("ok", 0)
            err = r.get("err", 0)
            rows.append({"tool": name, "calls": c, "ok": ok, "err": err,
                         "err_pct": (100 * err / c) if c else 0})
        return {"turns": turns, "parse_fail": pf,
                "parse_fail_pct": (100 * pf / turns) if turns else 0,
                "rows": rows}

    def tool_stats_pretty(self, top: int = 12) -> str:
        ts = self.tool_stats
        turns = ts.get("turns", 0)
        pf = ts.get("parse_fail", 0)
        pf_pct = (100 * pf / turns) if turns else 0
        lines = [f"turns: {turns}   parse-fail: {pf} ({pf_pct:.0f}%)"]
        tools = ts.get("tools", {})
        for name, r in sorted(tools.items(), key=lambda kv: -kv[1].get("calls", 0))[:top]:
            c, ok, err = r.get("calls", 0), r.get("ok", 0), r.get("err", 0)
            lines.append(f"  {name}: {c}  (ok {ok} / err {err})")
        return "\n".join(lines)

    def append_summary(self, text: str) -> None:
        """Fold a gist line into the rolling episodic summary (bounded)."""
        text = (text or "").strip()
        if not text:
            return
        if self.episodic_summary:
            self.episodic_summary += " " + text
        else:
            self.episodic_summary = text
        # Bound the summary so it can't grow without limit; keep the tail
        # (most recent gist). ~1500 chars is a few hundred tokens.
        if len(self.episodic_summary) > 1500:
            self.episodic_summary = "..." + self.episodic_summary[-1500:]

    # Max length of the LLM-maintained plot summary (a few hundred tokens).
    PLOT_SUMMARY_MAX = 1200

    def set_plot_summary(self, text: str) -> None:
        """The LLM REPLACES its running plot summary with an updated version.
        This is the always-in-context 'story so far' the agent maintains itself
        (for full detail it uses recall/quests tools). Bounded so it can't bloat
        the context."""
        text = (text or "").strip()
        if not text:
            return
        self.episodic_summary = text[:self.PLOT_SUMMARY_MAX]
        self.plot_summary_turn = self.turn_counter
        self.summary_news = []

    def summary_due(self) -> str:
        """Why the plot summary needs rewriting now, or '' if it doesn't."""
        age = (self.turn_counter - self.plot_summary_turn
               if isinstance(self.plot_summary_turn, int) else None)
        news = list(dict.fromkeys(self.summary_news))[-4:]
        if not news and age is not None and age < 200:
            return ""
        return ("story_so_far was written " + (f"{age} turns ago" if age is not None else "long ago")
                + (". Since then " + "; ".join(news) if news else "")
                + ". Send a new \"plot_summary\" with your next action.")

    def arrive_in(self, tx: int, ty: int) -> str:
        """Note coming to another town. Returns its name on arrival, else ''."""
        town = self.town_at(tx, ty)
        was, self.last_town = getattr(self, "last_town", None), town or getattr(self, "last_town", None)
        if town and was and town != was:
            self.summary_news.append(f"you came to {town}")
            return town
        return ""

    # Phrases whose presence makes an old dialogue line worth preserving as gist
    # when it scrolls out of the raw window (clues/tasks), vs. dropping chit-chat.
    _KEEP_GIST = (
        "must", "need", "should", "find", "bring", "fetch", "seek", "go to",
        "password", "key", "quest", "task", "search", "look for", "deliver",
        "rescue", "retrieve", "secret", "hidden", "murder", "kill", "steal",
        "beware", "danger", "north", "south", "east", "west", "gold", "reward",
    )

    def fold_dialogue_into_summary(self, keep_recent: int) -> int:
        """Compress dialogue older than the most-recent `keep_recent` entries
        into the episodic summary (extractive: keep clue/task-like NPC lines),
        then drop them from the raw window. Returns how many were folded.

        This is the core of the context-budget strategy: instead of merely
        dropping old lines, their gist survives in a compact running summary."""
        if len(self.dialogue_history) <= keep_recent:
            return 0
        old = self.dialogue_history[:-keep_recent] if keep_recent > 0 else self.dialogue_history[:]
        kept = []
        for e in old:
            said = e.get("said") or e.get("me") or ""
            low = said.lower()
            who = e.get("npc") if "npc" in e else "you"
            if any(k in low for k in self._KEEP_GIST) and len(said) > 15:
                kept.append(f"{who}: {said[:100]}")
        # (Not folded into the plot summary any more: that is the agent's own
        # text, and every line is in the speaker's record, where recall finds it.)
        n = len(old)
        self.dialogue_history = self.dialogue_history[-keep_recent:] if keep_recent > 0 else []
        return n

    # ----- mental map / places -------------------------------------------
    def merge_npc(self, from_name: str, to_name: str) -> None:
        """Merge a generic-role NPC record (e.g. 'shopkeeper') into the real-name
        record (e.g. 'Apollonia') once the name is revealed, so one NPC isn't
        split across two records. Combines transcript, topics, notes, counts."""
        if not from_name or not to_name or from_name == to_name:
            return
        src = self.npcs.get(from_name)
        if not src:
            return
        dst = self.npcs.setdefault(to_name, {"name": to_name, "times_talked": 0,
                                             "notes": []})
        dst["name"] = to_name
        dst["times_talked"] = dst.get("times_talked", 0) + src.get("times_talked", 0)
        # Merge list fields (dedup, preserve order).
        for fld in ("transcript", "topics_offered", "topics_asked", "notes"):
            merged = list(dst.get(fld, []))
            for item in src.get(fld, []):
                if item not in merged:
                    merged.append(item)
            if merged:
                dst[fld] = merged[-80:] if fld == "transcript" else merged[-40:]
        if src.get("last_pos") and not dst.get("last_pos"):
            dst["last_pos"] = src["last_pos"]
        del self.npcs[from_name]

    def mark_searched_empty(self, tx: int, ty: int, name: str = "body") -> None:
        """Remember a spot searched and found EMPTY so the agent stops returning
        to the same looted body/container (short-term-memory aid)."""
        key = f"{name}@{int(tx)},{int(ty)}"
        self.searched_empty[key] = {"name": name, "tx": int(tx), "ty": int(ty)}
        # Keep a bounded, recent set.
        if len(self.searched_empty) > 20:
            for k in list(self.searched_empty)[:-20]:
                del self.searched_empty[k]
        # NOTE: we do NOT rewrite the LLM's own plot summary here - editing its
        # prose with regex is fragile and can mangle unrelated text. Instead the
        # empty spots are surfaced authoritatively via already_searched_empty in
        # the per-turn state, and the goto-guard intercepts repeat visits. The
        # LLM updates its own narrative when prompted by those signals.

    def searched_empty_view(self, limit: int = 8) -> list:
        """Recent already-searched-empty spots for the prompt, so the agent
        knows 'I already checked there, it was empty - don't go back'."""
        items = list(self.searched_empty.values())[-limit:]
        return [f"{r.get('name')} at ({r.get('tx')},{r.get('ty')})" for r in items]

    def record_place(self, name: str, tx: int, ty: int,
                     kind: str = "place", note: str = "") -> None:
        """Remember a discovered location so it can be navigated to later."""
        if not name:
            return
        key = _slug(name)
        rec = self.places.setdefault(key, {"name": name, "kind": kind})
        rec["name"] = name
        rec["tx"] = int(tx)
        rec["ty"] = int(ty)
        if kind and kind != "place":
            rec["kind"] = kind
        if note:
            rec["note"] = note[:120]

    TOWN_REACH = 190        # tiles from a town's middle that still count as it

    def town_at(self, tx, ty) -> str:
        """The town marked nearest to a tile, if it is within reach of one."""
        best, name = self.TOWN_REACH + 1, ""
        for r in self.places.values():
            if r.get("kind") == "town":
                d = max(abs(r["tx"] - tx), abs(r["ty"] - ty))
                if d < best:
                    best, name = d, r["name"]
        return name

    def places_for_prompt(self, tx: int, ty: int, limit: int = 12) -> list:
        """Towns, then the named spots nearest you. Furniture and "where I
        opened X" marks are still there for goto and recall, just not listed."""
        def line(r):
            dx, dy = r["tx"] - tx, r["ty"] - ty
            way = ("N" if dy < -1 else "S" if dy > 1 else "") + ("E" if dx > 1 else "W" if dx < -1 else "")
            return (max(abs(dx), abs(dy)),
                    f"{r['name']} ({r['tx']},{r['ty']}) {max(abs(dx), abs(dy))} {way or 'here'}"
                    + (f" - {r['note']}" if r.get("note") else ""))
        towns = [line(r) for r in self.places.values() if r.get("kind") == "town"]
        spots = [line(r) for r in self.places.values()
                 if r.get("kind") in ("marked", "building", "shop", "landmark")
                 and not str(r.get("name", "")).startswith("where I ")]
        return ([f"town: {t}" for _, t in sorted(towns)]
                + [t for d, t in sorted(spots)[:limit] if d <= 400])

    # ----- the trail: ways walked ----------------------------------------
    def record_trail(self, a, b) -> None:
        """You walked from tile a to tile b in one go."""
        if a == b or max(abs(a[0] - b[0]), abs(a[1] - b[1])) > 110:
            return
        i, j = self._trail_node(a), self._trail_node(b)
        e = [min(i, j), max(i, j)]
        if i != j and e not in self.trail["edges"]:
            self.trail["edges"].append(e)

    def _trail_node(self, t) -> int:
        nodes = self.trail["nodes"]
        for k, n in enumerate(nodes):
            if max(abs(n[0] - t[0]), abs(n[1] - t[1])) <= 3:
                return k
        nodes.append([int(t[0]), int(t[1])])
        return len(nodes) - 1

    def find_route(self, a, b, reach: int = 45, avoid=()) -> list:
        """Points to walk through from a to b along ways walked before, or []
        if they do not join up. The ends may be a short way off the trail."""
        import heapq
        nodes = self.trail["nodes"]

        def d(p, q):
            return max(abs(p[0] - q[0]), abs(p[1] - q[1]))
        near: dict = {}
        for i, j in self.trail["edges"]:
            near.setdefault(i, set()).add(j)
            near.setdefault(j, set()).add(i)
        for i in range(len(nodes)):      # ways that cross or run side by side
            for j in range(i):
                if d(nodes[i], nodes[j]) <= 8:
                    near.setdefault(i, set()).add(j)
                    near.setdefault(j, set()).add(i)
        # Off the trail counts for more: that ground is not known to be open.
        # (avoid: (from, to) pairs found to be blocked.)
        heap = [(4 * d(a, n), k, -1) for k, n in enumerate(nodes) if d(a, n) <= reach + 20
                and (tuple(a), tuple(n)) not in avoid]
        heapq.heapify(heap)
        came: dict = {}
        best, end = None, None
        while heap:
            cost, k, frm = heapq.heappop(heap)
            if k in came:
                continue
            came[k] = frm
            if d(nodes[k], b) <= reach:
                total = cost + 2 * d(nodes[k], b)
                if best is None or total < best:
                    best, end = total, k
            if best is not None and cost >= best:
                break
            for m in near.get(k, ()):
                if m not in came and (tuple(nodes[k]), tuple(nodes[m])) not in avoid:
                    heapq.heappush(heap, (cost + d(nodes[k], nodes[m]), m, k))
            # Pieces of trail with a gap between them (a walk broken off): across
            # it is unknown ground, so only where no walked way is near as short.
            for m, n in enumerate(nodes):
                gap = d(nodes[k], n)
                if (m not in came and m not in near.get(k, ()) and gap <= 60
                        and (tuple(nodes[k]), tuple(n)) not in avoid):
                    heapq.heappush(heap, (cost + 3 * gap + 20, m, k))
        path = []
        while end is not None and end >= 0:
            path.append(list(nodes[end]))
            end = came[end]
        return path[::-1]

    def place_rec(self, name: str):
        rec = self.places.get(_slug(name))
        if rec:
            return rec
        # fuzzy: substring match on names
        low = (name or "").lower()
        for r in self.places.values():
            if low and low in r.get("name", "").lower():
                return r
        return None

    def place_pos(self, name: str):
        rec = self.place_rec(name)
        return [rec.get("tx"), rec.get("ty")] if rec else None

    def places_view(self, here_tx: int = 0, here_ty: int = 0, limit: int = 12) -> list:
        """Known places, nearest first, with rough direction from 'here'."""
        out = []
        for r in self.places.values():
            dx = r.get("tx", 0) - here_tx
            dy = r.get("ty", 0) - here_ty
            out.append((abs(dx) + abs(dy),
                        {"name": r.get("name"), "kind": r.get("kind", "place"),
                         "dx": dx, "dy": dy}))
        out.sort(key=lambda t: t[0])
        return [o for _, o in out[:limit]]

    def unexplored_bearing(self, here_tx: int, here_ty: int, region: str = "world"):
        """Return an (dx, dy) unit-ish vector pointing toward the LEAST-explored
        direction, based on the visited-cell fog of war. Used to send the agent
        toward genuinely NEW territory (discover new buildings) instead of
        shuffling within the already-explored pocket. Returns None if we have
        too little data to judge. General - no map/quest specifics."""
        cells = self.visited_cells.get(region, [])
        if len(cells) < 3:
            return None
        hcx, hcy = int(here_tx) // self.MAP_CELL, int(here_ty) // self.MAP_CELL
        # Count visited cells in each of the 8 compass sectors around us.
        import math
        sectors = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0),
                   "ne": (1, -1), "nw": (-1, -1), "se": (1, 1), "sw": (-1, 1)}
        visited_dir = {k: 0 for k in sectors}
        for c in cells:
            try:
                cx, cy = (int(v) for v in c.split(","))
            except ValueError:
                continue
            ddx, ddy = cx - hcx, cy - hcy
            if ddx == 0 and ddy == 0:
                continue
            # nearest sector by dot product
            best_k, best_dot = None, -1e9
            mag = math.hypot(ddx, ddy) or 1
            for k, (sx, sy) in sectors.items():
                smag = math.hypot(sx, sy) or 1
                dot = (ddx * sx + ddy * sy) / (mag * smag)
                if dot > best_dot:
                    best_dot, best_k = dot, k
            if best_k:
                visited_dir[best_k] += 1
        # The least-visited sector is the most unexplored direction.
        least = min(visited_dir, key=lambda k: visited_dir[k])
        return sectors[least]

    def record_visit(self, tx: int, ty: int, region: str = "world") -> None:
        """Mark the avatar's current cell as explored (coarse fog-of-war). Cheap
        and bounded: rounds to MAP_CELL-sized cells and stores per region."""
        cx, cy = int(tx) // self.MAP_CELL, int(ty) // self.MAP_CELL
        cells = self.visited_cells.setdefault(region, [])
        key = f"{cx},{cy}"
        if key not in cells:
            cells.append(key)
            if len(cells) > 4000:      # keep it bounded across a huge world
                del cells[:len(cells) - 4000]

    def navigation_summary(self, here_tx: int, here_ty: int,
                           limit: int = 14) -> list:
        """A STRUCTURED, text-first navigation aid - what a human's mental map
        gives you and what an LLM reasons over far better than ASCII art: every
        known landmark as {name, tile, dir, dist, reachable_hint}, nearest
        first. The agent can 'goto <name>' directly; it does NOT need to parse
        the grid. Distances are tile counts; dir is an 8-way compass bearing.

        This is the MENTAL MAP, so it lists only NAVIGATIONAL ANCHORS (buildings,
        landmarks, gates, wells, town areas) - NOT transient objects (a book, a
        bag, a cauldron) which would clutter it. Those objects stay in
        known_places and remain goto-able; they just don't pollute the map the
        agent reasons over. Co-located entries (within a couple tiles) are
        collapsed to a single best-named anchor."""
        def _bearing(dx: int, dy: int) -> str:
            # screen/world: +x = east, +y = south
            ns = "N" if dy < -1 else ("S" if dy > 1 else "")
            ew = "E" if dx > 1 else ("W" if dx < -1 else "")
            return (ns + ew) or "here"
        # Kinds that are real navigational anchors (structure), vs object-kinds.
        ANCHOR_KINDS = {"home", "landmark", "building", "area", "gate",
                        "shop", "temple", "inn"}

        def _is_anchor(r: dict) -> bool:
            kind = (r.get("kind") or "").lower()
            nm = (r.get("name") or "").lower()
            if kind in ANCHOR_KINDS:
                return True
            # Auto-generated "where I searched/found ..." marks and object-kinds
            # (seen/container) are NOT anchors - keep the map clean.
            if kind in ("seen", "container", "marked"):
                return False
            if nm.startswith("where i "):
                return False
            return True  # user-annotated or unclassified -> keep as an anchor

        anchors = [r for r in self.places.values() if _is_anchor(r)]
        # De-duplicate anchors that sit on ~the same spot (within 2 tiles):
        # keep the one with the most descriptive (longest, non-generic) name.
        GENERIC = {"sign", "well", "stairs", "body", "gateway"}

        def _name_score(r: dict) -> int:
            nm = (r.get("name") or "")
            return (0 if nm.lower() in GENERIC else 10) + len(nm)
        kept: list = []
        for r in sorted(anchors, key=_name_score, reverse=True):
            tx, ty = r.get("tx", 0), r.get("ty", 0)
            if any(abs(tx - k.get("tx", 0)) + abs(ty - k.get("ty", 0)) <= 2
                   for k in kept):
                continue
            kept.append(r)
        out = []
        for r in kept:
            nm = r.get("name", "")
            tx, ty = r.get("tx", 0), r.get("ty", 0)
            dx, dy = tx - here_tx, ty - here_ty
            dist = abs(dx) + abs(dy)
            out.append({
                "name": nm,
                "tile": [tx, ty],
                "dir": _bearing(dx, dy),
                "dist": dist,
                "kind": r.get("kind", ""),
                **({"note": r["note"]} if r.get("note") else {}),
            })
        out.sort(key=lambda e: e["dist"])
        return out[:limit]

    # What the country is like, as the game's survey of it says.
    LAND = {"^": "cliff, mountain or cave rock", "~": "water", "%": "swamp", "-": "road or bare earth"}

    def area_window(self, here_tx: int, here_ty: int, region: str = "world",
                    across: int = 61, down: int = 41) -> dict:
        """The squares round the avatar that he has walked or seen, as the game's
        "survey_land" wants them: what it tells of is never more than these."""
        c = self.MAP_CELL
        walked: set = set()
        for k in self.visited_cells.get(region, []):
            try:
                x, y = k.split(",")
                walked.add((int(x), int(y)))
            except ValueError:
                continue
        # The ways between, too: a turn is only its end point.
        nodes, edges = self.trail.get("nodes", []), self.trail.get("edges", [])
        for e in edges if region == "world" else []:
            if max(e[0], e[1]) >= len(nodes):
                continue
            (x0, y0), (x1, y1) = nodes[e[0]][:2], nodes[e[1]][:2]
            n = max(abs(x1 - x0), abs(y1 - y0)) // c + 1
            for t in range(n + 1):
                walked.add(((x0 + (x1 - x0) * t // n) // c, (y0 + (y1 - y0) * t // n) // c))
        walked.add((here_tx // c, here_ty // c))
        # The game view reaches some 19 tiles to each side and 12 up and down.
        seen = {(x + i, y + j) for x, y in walked for i in range(-2, 3) for j in range(-1, 2)}
        left, top = max(0, here_tx // c - across // 2), max(0, here_ty // c - down // 2)
        return {"walked": walked, "left": left, "top": top, "across": across, "down": down,
                "ask": {"type": "survey_land", "x0": left * c, "y0": top * c, "w": across, "h": down,
                        "seen": "".join("1" if (left + i, top + j) in seen else "0"
                                        for j in range(down) for i in range(across))}}

    def render_area_map(self, here_tx: int, here_ty: int, region: str = "world",
                        survey=None, window: "dict | None" = None) -> str:
        """The country around the avatar, from memory: where he has walked, what
        was in view from there, the buildings found, and what was never seen.
        "survey": the game's answer to area_window()["ask"], for the lie of the land."""
        c = self.MAP_CELL
        win = window or self.area_window(here_tx, here_ty, region)
        left, top, across, down = win["left"], win["top"], win["across"], win["down"]
        sv = survey if isinstance(survey, dict) and survey.get("ok") else None
        grid = []
        for j in range(down):
            row = []
            for i in range(across):
                k = j * across + i
                if win["ask"]["seen"][k] != "1":
                    row.append(" ")
                elif not sv:
                    row.append(".")
                else:
                    land = sv["land"][k]
                    row.append(land if land in self.LAND else "." if sv["walk"][k] == "1" else ":")
            grid.append(row)

        def put(x, y, ch, on=None):     # "on": only over these
            if 0 <= x - left < across and 0 <= y - top < down:
                if on is None or grid[y - top][x - left] in on:
                    grid[y - top][x - left] = ch
                return True
            return False
        for x, y in win["walked"]:
            put(x, y, "+", ".: " if sv else None)
        named = []
        for r in self.buildings.values() if region == "world" else []:
            if self.is_not_a_building(r):
                continue
            inside = False
            for x in range(r["x0"] // c, r["x1"] // c + 1):
                for y in range(r["y0"] // c, r["y1"] // c + 1):
                    # A cave was noted as one great building: leave its rock be.
                    inside = put(x, y, "#" if r.get("visited") else "?", ".:- +" if sv else None) or inside
            if inside and (r.get("sign") or not r.get("visited")):
                named.append(f"{r['id']} {r.get('sign') or r.get('looks_like') or 'building'}"
                             f" ({(r['x0'] + r['x1']) // 2},{(r['y0'] + r['y1']) // 2})"
                             + ("" if r.get("visited") else " not entered"))
        towns = [r for r in self.places.values() if r.get("kind") == "town"]
        for r in towns:
            if put(r["tx"] // c, r["ty"] // c, "T"):
                named.insert(0, f"T {r['name']} ({r['tx']},{r['ty']})")
        put(here_tx // c, here_ty // c, "@")
        head = " " * 6 + "".join(f"{(left + i) * c:<10}" for i in range(0, across, 10))
        rows = [f"{(top + j) * c:>5} " + "".join(g).rstrip() for j, g in enumerate(grid)]
        key = ("@ you, + walked, " + (
            "".join(f"{k} {v}, " for k, v in self.LAND.items())
            + ". other ground you can walk to from here, : ground seen but with no way to it over "
              "what you have seen, " if sv else ". seen in passing, ")
            + "# building you have been in, ? building not entered, T town, blank = NEVER SEEN.")
        out = [f"MAP, north up, {c} tiles to a character; tx along the top, ty down the side.", key,
               head, *rows]
        if sv:
            out.append(self._edges_of_the_known(sv, here_tx, here_ty))
        if named:
            out.append("; ".join(named[:40]))
        return "\n".join(out)

    @staticmethod
    def _edges_of_the_known(sv: dict, tx: int, ty: int) -> str:
        """Where one can walk from here into what was never seen, nearest first:
        neighbouring squares told as one."""
        left, groups = [tuple(b) for b in sv.get("beyond") or []], []
        while left:
            group, todo = [], [left.pop()]
            while todo:
                a = todo.pop()
                group.append(a)
                near = [b for b in left if abs(a[0] - b[0]) <= 12 and abs(a[1] - b[1]) <= 12]
                for b in near:
                    left.remove(b)
                todo += near
            groups.append(group)
        full = {"n": "north", "e": "east", "s": "south", "w": "west"}
        told = []
        for g in sorted(groups, key=lambda g: min(abs(x - tx) + abs(y - ty) for x, y, _ in g)):
            x, y, _ = min(g, key=lambda b: abs(b[0] - tx) + abs(b[1] - ty))
            ways = [d for d in "nesw" if any(b[2] == d for b in g)]
            told.append(f"({x},{y}) " + "/".join(full[d] for d in ways))
        more = " It goes on beyond the edge of this map too." if sv.get("off_map") else ""
        if not told:
            return ("UNEXPLORED: none. Everywhere you can walk to from here, on this map, you have "
                    "seen." + more)
        return (f"UNEXPLORED, and you can walk there from here ({len(told)} places, nearest first): "
                + "; ".join(told[:12]) + "." + more)

    # ----- automatic knowledge capture -----------------------------------
    # Phrases that suggest an NPC is giving a task/lead worth remembering as a
    # quest.  General across the game - not tied to any specific puzzle.
    _QUEST_HINTS = (
        "must", "need to", "should", "find", "bring", "fetch", "seek",
        "go to", "travel to", "help me", "please", "task", "quest", "mission",
        "password", "key", "search", "look for", "deliver", "rescue", "retrieve",
        "speak to", "talk to", "ask ", "tell ", "return to", "report",
    )
