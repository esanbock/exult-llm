"""driver.py - Let an Ollama-hosted LLM play Ultima VII through Exult.

Runs an observe -> think -> act loop:
  1. observe(): pull the current game state (JSON) from the Exult bridge.
  2. think(): send the state to Ollama and ask for reasoning + the next action.
  3. act(): forward the chosen action to Exult.

Optionally opens a live "LLM thinking" window (--show-thoughts) that displays
the observation, dialog/characters/objects, the model's reasoning, and the
chosen action each turn.

Prerequisites:
  * Build Exult with USE_LLM_AGENT and run it with:  Exult.exe --bg --nomenu --llmagent
    (--nomenu skips the intro/menu and drops straight into the game world.)
  * Have Ollama running with a model pulled, e.g.:   ollama run llama3.1
  * Game data installed (see tools/llm_agent/README.md).

Usage:
  python driver.py --model llama3.1 --steps 50 --show-thoughts
  python driver.py --dry-run --show-thoughts        # no Ollama; scripted moves
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

from exult_client import ExultClient
from ollama_client import OllamaClient
from thoughts_window import ThoughtsWindow
from knowledge import KnowledgeBase

# --- Independently live-editable prompt sections -------------------------
# These three constants hold the DEFAULT text for the MISSION, INTERACTION and
# WISDOM sections of the system prompt. They are spliced into SYSTEM_PROMPT in
# their original positions so the rendered prompt is byte-identical to before.
# At runtime each section can be overridden (without restart) via the GUI, which
# writes prompt_sections.json next to this module; see get_effective_system_prompt.
#
# The INTERACTION section, the protocol, the state and the tools say how the game and
# the interface WORK, never how to play. Advice on playing is the MISSION, the WISDOM
# and what stands between [[tip]] marks: all left out when advice is off.
DEFAULT_MISSION = """\
# MISSION (your purpose - let this drive every decision)
You are the Avatar, hero of Ultima VII: The Black Gate - a VAST open-world epic.
This is NOT a small mystery to solve in one town; it is a world-spanning journey:
a long main story about a larger conspiracy and a powerful hidden threat, told
across many towns, dungeons, and companions over dozens of hours. You discover
your goals by playing - there is no scripted objective handed to you.

THINK IN A HIERARCHY OF PURPOSE (this is the most important habit):
  * THE MAIN STORY (top) - the overarching journey. Everything serves this.
  * QUESTS (middle) - substantial objectives you discover (help this town,
    find this person, reach that place).
  * TASKS (bottom) - the concrete steps of a quest (search a body, read a sign,
    take a key, open a door).
An early task is almost always just an ON-RAMP - a small thing that, once done,
POINTS YOU OUTWARD to something bigger (a person to find, a place to travel to,
a town to leave for). When you finish a task, do NOT keep poking the same small
area: bank what you learned and FOLLOW THE THREAD OUTWARD to the next, larger
step. If you've been in one building/spot for many turns, you are almost
certainly done there - LEAVE and advance. The world is enormous; the story is
out there, not in this room.

Finding someone you only know by description ("the blacksmith's son", "the
mayor"): you can't type a question - conversations offer fixed topics. Talk to
people you haven't met yet (names appear once you've met them) and choose the
topics that relate, and look inside homes and workplaces; people keep schedules,
so they're at home, at work or at the inn depending on the hour. Re-reading
your notes won't reveal what you were never told.

General principles (apply to ANY situation, not one specific puzzle):
  * INVESTIGATE by talking: NPCs are your main source of information and quests.
    Ask them their name, job, and EVERY topic offered. Asking one topic often
    reveals new topics, so keep asking until there are no new ones left - a
    single overlooked topic can hold the key clue.
  * GREET NEW PEOPLE: whenever you encounter someone you have NOT talked to yet
    (status "new" in nearby), talk to them before moving on - even while you are
    pursuing another goal. Every new person may give you a quest, a clue, an
    item, or offer to JOIN YOUR PARTY (companions are extremely valuable). Do
    not walk past unmet people to chase a single objective; a hint to find a
    specific person is NOT a reason to ignore everyone else you pass.
  * FOLLOW LEADS OUTWARD: when someone mentions a person, place, item, or event,
    treat it as a lead pointing to your NEXT bigger step - pursue it, travel to
    it, leave the current area for it. Use your journal to remember leads."""

DEFAULT_INTERACTION = """\
SPACE: a 2D tile grid seen from above. Every position is an ABSOLUTE tile
  (tx,ty): tx grows to the east, ty to the south. tz is the height: 0 = ground,
  above 0 = up, below 0 = underground. "dir" ("NE 5") is the way and the distance
  from you, in tiles. Anything you use, open or take must be within a few tiles.
DOORS AND LOCKS: a closed door is opened with "open", or by a "goto" through it.
  A locked door or chest opens to its own key ("unlock" tries all that you carry)
  or a lockpick ("use" it "on" the door), and some can be broken with "attack".
CONTAINERS AND BODIES: "open" shows what is inside; "take" takes one thing (with
  tx, ty: the one lying there), "loot" everything. Either goes into a companion's
  pack with "to": "<name>"; each of you can carry only so much.
PROPERTY: "owned":true marks somebody's property. Taking it, or using it up where
  it lies, is theft: people who see it call the guards, who arrest or attack you.
TRADE: buying and selling are done by talking to a vendor, through the topics
  offered. The price comes out of the whole party's gold.
FOOD: food goes down with time; at 0 one starves and loses health. Eating is
  "use" on a food item, with "on" for a companion.
HEALTH: hp is the health left, max_hp all there is. It is lost to blows, poison,
  traps and hunger, and comes back slowly with time.
COMBAT: nobody in the party strikes back unless in combat mode ("combat", or an
  "attack"). Fights give experience, which raises your level.
MAGIC: a spell of circle N needs level N, N mana and one of each reagent it names;
  circle 0 needs nothing. Mana comes back with time.
TIME: people keep hours: asleep at night, at work or elsewhere by day."""

DEFAULT_WISDOM = """\
RPG PLAYER WISDOM (seasoned-player habits):
  * EXHAUST DIALOGUE: ask every topic (names, jobs, proper nouns) - clues hide in
    skipped topics.
  * EXPLORE EVERYWHERE: enter every building; open doors ('+') - rooms hold
    people, loot, and clues.
  * OPEN AND LOOT: OPEN every container and body, then TAKE what is useful;
    try levers/switches. SELF-CHECK "what_i_have_actually_done": if opened/
    picked-up are ~0 while you keep talking, the answer you need is a PHYSICAL
    thing to find - go open containers and bodies.
  * GATHER USEFUL THINGS: collecting items is almost always good - hoard. Take
    gold, food, keys, weapons, armour, potions, scrolls, reagents, tools, and
    any odd item (may be a quest item, sellable, or useful later). When you
    'open' a container/body, 'loot' it unless something is clearly owned.
  * WHERE SUPPLIES COME FROM: buy from vendors ('talk' + trade gold), loot
    defeated enemies ('attack' -> 'open' body -> 'take'), or find gear/food lying
    in buildings/containers. Restock food BEFORE you starve.
  * MANAGE THE WHOLE PARTY: companions get hungry and say so - feed them too.
    'give' items to a member by name ({"type":"give","item":"bread","to":"Iolo"});
    'inventory' lists what each carries, so you can balance food/gear/keys.
  * STEALING HAS CONSEQUENCES: taking "owned" items if witnessed angers people/
    summons guards. Unowned items and loot from the dead are free.
  * FIGHT TO GROW: winnable fights give XP/levels ("combat"/"attack"); flee ones
    that would kill you.
  * KEEP MOVING THE STORY: act purposefully; once you've exhausted a person/place
    (check action_log), LEAVE and work a different quest.
    Don't re-interview people (esp. party) with nothing new.
  * ONLY CLAIM WHAT YOU HAVE: never say you hold/know something unless it's in
    your inventory/notes/transcript NOW; else go get it. Don't guess or invent.
  * RESOLVE ONLY WHEN DONE: mark a quest done ONLY when its concrete goal is met;
    if you can't point to the result, keep it open. Keep plot_summary/notes true
    - don't record a step until it actually happened.
  * AVOID CIRCULAR PLANS: if a plan needs the thing it's meant to produce, find
    what UNLOCKS the blocker first; do multi-step paths A->B->C in order.
  * SURVIVE: when food is low, EAT ("use" a food item); heal when hurt; avoid
    needless danger."""

SYSTEM_PROMPT = """\
You play Ultima VII: The Black Gate as the Avatar, leader of a party. The only
way to affect the game is to call one TOOL per turn, in the JSON form below.

""" + DEFAULT_MISSION + """

""" + DEFAULT_WISDOM + """

# PROTOCOL
Each turn you receive a STATE object and reply with EXACTLY one JSON object:
"action" first, with the tool's parameters beside its "type", and "reason" last,
one short clause (~12 words). Nothing before or after it: no preamble, markdown
or code fences. A reply that runs into the token limit is lost.
  {"action": {"type": "move", "dir": "n"}, "reason": "head north"}
  {"action": {"type": "answer", "index": 0}, "reason": "ask his name"}

YOUR MEMORY: you remember nothing from one turn to the next except what is in
the STATE. These optional fields go beside "action" in the same reply, cost no
turn, and change what you will be shown from then on:
  "quest": {"title": "...", "next": "...", "where": "...", "who": "...",
            "why": "...", "notes": "...", "priority": 1-9, "done": true}
        Record a goal, or change the one with that title (give only what
        changes). "next" = the next concrete step; "where"/"who" = the place and
        person for that step; "why" = what makes you think so. A new "next"
        replaces the old one, which moves to "steps_before". "notes" are added
        to the notes there are. "done": true finishes the quest. Priority 1 is
        the highest.
  "current_quest": "<title>"   the quest you are working on now. It is shown to
        you in full, the others in one line each.
  "drop_quest": "<title>"      remove a duplicate or a goal that is void.
  "person": {"name": "...", "note": "..."}   your note on someone. What people
        say is kept word for word for you (see "recall").
  "topic": {"name": "...", "note": "..."}    the same for a place, a group, a
        thing or a mystery.
  "plot_summary": "..."        the story so far in your own words (<=1000
        characters). Replaces the last one.
Each takes one object or a list of them. Example:
  {"action": {"type": "answer", "text": "bye"},
   "quest": {"title": "Find the missing ring", "next": "Ask the innkeeper who
             slept upstairs", "where": "the inn", "who": "the innkeeper",
             "why": "the maid heard steps at night"},
   "person": {"name": "Anna", "note": "sure it was a guest"},
   "reason": "she has told me all she knows"}

# GAME MECHANICS: CONVERSATIONS
The game stands still while you talk: nothing but talking works until the
conversation ends.
  * With "conversation_active" true there are choices on screen: "answer" one, by
    its index or its text. A topic may bring up new topics.
  * Otherwise the speaker has more to say: "continue".
  * "bye" (or the like) ends the talk when it is offered; else it ends by itself.
  * What a person will talk about changes with what you have done, learned or
    carry.

# GAME MECHANICS: THE WORLD
""" + DEFAULT_INTERACTION + """

# STATE SCHEMA (what you receive each turn; empty fields are left out)
  alert     - what came of your last action, where that needs saying, and messages
              typed by the operator, the person who runs this game.
  operator_hints - the operator's recent messages.
  turn      - the number of this turn.
  hungry    - who needs to eat: HUNGRY at food 9 or less, VERY HUNGRY at 4,
              STARVING (losing health) at 0.
  wounded   - who is below full health, worst first.
  poisoned  - who is losing health to poison.
  enemies   - hostile creatures in sight, nearest first: way and distance, how far
              they were before, whom they attack. "no way between you" = it cannot
              walk to you, nor you to it, within about 30 tiles.
  hazards   - what lies about that hurts whoever steps on it, such as caltrops or
              fire, and where.
  standing_by - you are under attack and not in combat mode.
  fight     - blows struck near you since your last turn: who hit whom, for how
              much, and who was killed. "caltrops, at (x,y)" or "nobody struck: a
              trap, fire or sickness, at (x,y)" = harm that no one dealt. Spells
              that failed are here too.
  health_changed - whose health changed since your last turn.
  music_changed - music that began since your last turn: track number, its name if
              it has one, and where you stood.
  teleported - since your last turn something moved you at a stroke, from where to
              where.
  player    - you: tx, ty, tz, hp, max_hp, hp_pct, gold (the whole party's), food,
              conditions (poisoned, asleep...), standing_on, worn, carrying,
              fights_with (the weapon: melee, ranged or thrown, its reach in tiles,
              the damage it adds to a blow with its ammunition, a blow being that
              and 1 to a third of your strength, less the foe's armour; if it takes
              two hands; what else it does; and what there is to shoot or throw),
              other_weapons (the same for the others you carry), stats; with a spellbook mana
              and spells: what each costs and how many the reagents are enough for.
  time_of_day, hour (0-23), is_night - the clock.
  in_combat - whether you are in combat mode.
  under_sail - where the ship you are sailing is.
  you_appear_to_be_in, you_are_in_or_at, room_description - the place you are in.
  conversation_in_progress - true while somebody is talking with you.
  conversation_active - true when there are choices to answer.
  npc_text  - what was said last; a companion who speaks up is named in [ ].
  answers   - the choices; "(continue ...)" alone = the speaker has more to say.
  conversation_options - the same with their index; [asked] = you asked this
              person that before.
  not_yet_asked_this_npc - topics this person has offered that you have not asked.
  my_notes_on_them - your notes on the person you are talking with.
  number_question - the game asks for a number: the least, the most. "set_number".
  parting_words - the last thing said in the talk that just ended.
  ambient_speech - what people and creatures near you said aloud: {who, said}.
  nearby    - people and creatures: {name, tx, ty, tz, dir, status, HOSTILE or
              fierce_kind,
              condition}. status: new = you never talked; talked = you have.
              HOSTILE = it fights or hunts somebody. fierce_kind = of an evil or wild
              kind, but leaving everybody alone for now: it may turn on you, or not.
              "floor": "above yours" or "below yours", for who is on another.
              condition: sleeping, paralyzed, poisoned, charmed...; a sleeper
              cannot be talked to.
  party     - your companions: health, food, hunger, weapon (as fights_with), what
              they wear, how
              each fights if not "nearest", and whether they are with you.
  objects   - things: {name, tx, ty, tz, dir}. "body": a body that holds something;
              "searchable_container": a chest, desk, bag...; "contents": what was
              seen in it; "corpse_not_lootable": a body that holds nothing;
              "owned": somebody's property; "town_exit": a gate; "floor" as for
              nearby.
  doors     - {name, tx, ty, dir, closed, lock}. lock: "locked" = a key or a
              lockpick opens it; "magic" = held by a spell, no key or pick does.
  buildings_nearby - buildings, nearest first: id ("goto" takes it), what it looks
              like, size, what and whom you saw inside and when, whether you have
              been in.
  striking_sights - landmarks anywhere on the screen: moongates, rings of stones,
              altars, statues, ships, cave mouths..., how they look, and where. The
              important ones go into "places" by themselves.
  passed_on_your_walk - people, creatures, landmarks, bodies, chests and loose
              things you went past on the walk just made and no longer see, with
              where each was.
  map_open  - you hold a map open; the next action puts it away.

# YOUR MEMORY, AS SHOWN TO YOU (see also the fields under PROTOCOL)
  quests: {current: the quest you are on, in full; other_open: one line for each
      other quest; finished: how many are done}.
  story_so_far: your plot summary. story_so_far_update_due: why it needs
      rewriting now; send a new "plot_summary" with your next action.
  topics: your topics, newest first, each with its latest note.
  people_here: people in view that you have talked to: your notes on them, and
      the topics they offered that you have not asked about.
  people_met: everyone you have talked to, by the town they were last seen in.
  places: towns, then named spots near you: name (tx,ty) distance direction.
      "goto" any of them by name. "mark" adds one.
  recent_dialogue: the last things said. Older talk: "recall".
  action_log: what you did last, oldest first. "(why: ...)" is what you meant
      to do; only what comes after "->" is known to have happened.
  already_searched_empty: containers and bodies you found empty.

# TOOLS (the complete list of things you can do - nothing else is possible)
  goto    - Walk to a destination, around walls and through doors. params:
            {"name":"<person, thing, place or building id>"}, also one out of
            sight that you remember, or {"tx":N,"ty":N}; "tz":N for another
            height. "partial":true in the result = it walked part of the way, and
            another goto goes on from there. It keeps out of swamps, which poison
            the whole party; when there is no other way it says so, and
            {"wade":true} walks through. The same with caltrops and fire, which
            hurt: it goes round, says so when they bar the only way, and
            {"tread":true} walks over them. Caltrops can be taken up.
  move    - Walk a few tiles: {"dir":"n|ne|e|se|s|sw|w|nw","steps":N}, or to a tile:
            {"tx":N,"ty":N}.
  stop    - Stop walking. params: none.
  explore - Go into the nearest building you have not entered, else to the nearest
            unexplored ground. params: none, or {"dir":"n|ne|e|se|s|sw|w|nw"}.
  sail    - Steer the ship you are on to a spot, round the coasts and rocks, or to
            the water nearest it: {"tx":N,"ty":N}. Add "land":true to lie
            alongside the shore or dock nearest the spot, ready to go ashore.
            To set sail: go aboard up the gangplank, then "use" the "sails" - the
            ship must be yours (a deed). "use" the sails again to furl them, then
            the gang plank on the land side to go ashore.
  talk    - Start a conversation. params: {"name":"<person>"}. They must be awake
            and near.
  answer  - Reply in a conversation: {"index":N} (into "answers") or
            {"text":"..."}.
  continue - Hear what the speaker says next. params: none.
  set_number - Answer a "number_question". params: {"value":N}.
  open    - Open a door, container or body, or close a door. params:
            {"name":"..."} or {"tx":N,"ty":N}; none = the nearest door. The result
            lists the "contents"; nothing is taken.
  take    - Take one thing: out of a container or body, or lying loose. params:
            {"name":"<item>"}; none = the first.
  loot    - Take everything out of a container or body. params: {"name":"..."} or
            {"tx":N,"ty":N}; none = the nearest.
  close   - Close the open container, menu or map. params: none.
  dismiss - Close a sign, menu or popup. params: none.
  unlock  - Try your keys on a locked door or container, also one lying in a body.
            params: none = the nearest, or {"tx":N,"ty":N}, or {"name":"..."}.
  search_walls - Push on the walls within 5 tiles of you, to find a hidden
            door. params: none. It opens if there is one.
  use     - The double-click: operate a thing near you (well, winch, lever, bed,
            sextant, carriage, moongate) or one you or a companion carry (food,
            potion, scroll, light, tool). params: {"name":"<thing>"}, and
            {"tx":N,"ty":N} to choose between several lying near. What needs a
            target takes "on": a person or a thing near you; none = you, or the
            companion who carries it. E.g. {"name":"bread","on":"Iolo"}. What is
            pointed at a spot on the ground takes {"on_tx":N,"on_ty":N}.
  read    - Read a sign near you, or a book, scroll or letter, also one you carry.
            params: {"name":"..."}; none = the nearest sign. For papers inside a
            desk or chest give its tx,ty too, and "which":2 for the second one.
  give    - Hand an item to a person near you. params: {"item":"<item>",
            "to":"<name>"}. "from":"<companion>" hands over something THEY carry
            or wield, to you ("to":"me") or to another companion.
            "count":N = only that many of a pile (within the party).
  inventory - What you wear and carry, and the same for each companion under
            "party": {name, stats (with training_points left), worn, carried}.
            params: none.
  equip   - Wear or wield an item. params: {"name":"<item>"}; optional
            "who":"<companion>" = they wear it, not you.
  unequip - Take a worn item off, into the pack. params as for equip.
  drop    - Put an item down at your feet. params: {"name":"<item>"}; optional
            "tx","ty" = a spot in reach, "from":"<companion>" = something of
            theirs, "count":N = only that many of a pile.
  look    - Detailed description of your surroundings. params: none.
  examine - Look closely at one thing or person in sight: what it is, whether it
            opens, what lies right around it. params: {"name":"<thing>"}. Shown
            next turn as "examined", with a picture if you can see images.
  map     - The country around you as you remember it: where you walked, cliffs,
            water, swamp, roads and buildings, what can be reached from here, and
            where the unexplored begins. params: none. Shown next turn as
            "area_map".
  local_map - Map of the tiles in view, at your height, with a legend: what can be
            walked to and what stands in the way; the ways out on each side; which
            floors the stairs join; who and what is on other floors. params: none.
            Shown next turn as "local_map".
  screenshot - The game screen, attached to your next turn if you can see images:
            from above at an angle, north up; you are the one with blond hair and
            a red cape. params: none.
  mark    - Name the spot you are on (or {"tx","ty"}) for a later goto. params:
            {"name":"<name>"}; "kind":"town" for the middle of a town or village;
            optional "note".
  recall  - Search your whole memory for a person, place, thing or subject.
            params: {"name":"<a word or two>"}. Shown next turn as "recalled":
            all that person told you, your notes, your quests, and what anyone
            else has ever said about it.
  quests  - Every quest with all its notes. params: none, or {"finished":true}
            for the completed ones. Shown as "quest_detail".
  combat  - Draw weapons, the whole party, or put them away. params:
            {"on":true} or {"on":false}; none = the other way round.
  attack  - Attack a creature: {"name":"<creature>"}; none = the nearest hostile
            one. With "name", "tx" and "ty" of a THING (a locked chest, a door)
            you strike at that until it breaks, if it can.
  set_combat_mode - Whom the party goes for. params: {"mode": one of the below};
            "who":"<name>" for one of you alone. nearest, weakest, strongest,
            random; berserk = random or nearest, and never runs; flank = a foe
            another of you is fighting; protect = who attacks the one under
            protection ("protect":"<name>" puts one of you under it); defend = the nearest, or the weakest when below half
            health; flee = runs away; manual = only what you attack yourself.
            Each closes in to the reach of his weapon and strikes from there.
  cast    - Cast a spell from your spellbook. params: {"spell":"<name>"}, and for
            an aimed spell {"on":"<person, beast or thing in sight>"|"me"} or
            {"on_tx":N,"on_ty":N} for a spot. Both together pick one of several:
            {"on":"door","on_tx":N,"on_ty":N}.
  heal    - Use a bandage you carry. params: none.
  save    - Save the game. There is one save: it replaces the last one, and is what
            a restart loads. The driver also saves now and then. params: none.
  wait    - Let a moment pass. params: none.
  wait_until - Pass time until an hour: {"hour":0-23}, default 7. Ends early if one
            of you gets very hungry.

[[tip]]# HOW TO DECIDE (policy)
  1. If conversation_active -> "answer". Ask every topic in
     "not_yet_asked_this_npc"; "bye" only when nothing useful remains.
  2. Else if conversation_in_progress -> "continue".
  3. Your quests are your plan: pick the most important open one and act on it.
     Finish one ("done": true) only when it is truly achieved; drop it if it
     becomes void. Keep lasting insights in your topics.
  4. Talk to NEW people to discover quests. "recall" someone before going back.
  5. With no quest to act on and nobody new -> explore a new area.
  6. Open bodies and containers you pass, and take what is useful.
[[/tip]]"""


# --- Live-editable operator guidance -------------------------------------
# Operators can add/tweak GUIDANCE at runtime WITHOUT restarting: whatever is in
# prompt_extra.txt (next to this module, or set via the GUI "Edit prompt"
# window) is appended to the system prompt each turn. We re-read it only when
# the file's mtime changes, so it's cheap. The core protocol/schema/tool docs
# stay in SYSTEM_PROMPT (immutable) so live edits can never break JSON parsing.
_PROMPT_EXTRA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "prompt_extra.txt")
_prompt_extra_cache = {"mtime": None, "text": ""}

# Per-section OVERRIDES: operators can replace the MISSION / INTERACTION / WISDOM
# sections of SYSTEM_PROMPT at runtime WITHOUT restarting by editing (via the
# GUI) prompt_sections.json next to this module. Shape:
#   {"mission": "...", "interaction": "...", "wisdom": "..."}
# Any present key replaces that section's default text; absent keys keep the
# DEFAULT_ constant. Like prompt_extra, we re-read only when the file's mtime
# changes, so it's cheap. This is applied on top of SYSTEM_PROMPT, and THEN the
# prompt_extra.txt operator-guidance block is appended (as before).
_PROMPT_SECTIONS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "prompt_sections.json")
_prompt_sections_cache = {"mtime": None, "data": {}}
# Sentinel stored in the cache's mtime to FORCE a reload on next access. It can
# never equal a real mtime (a float) nor None (the "file absent" marker), so a
# reload always happens even when the file was just deleted.
_FORCE_RELOAD = object()



def _render_tips(text: str, keep: bool) -> str:
    """Resolve the [[tip]] marks: keep the marked advice, or leave it out."""
    if keep:
        return text.replace("[[tip]]", "").replace("[[/tip]]", "")
    text = re.sub(r"\[\[tip\]\].*?\[\[/tip\]\]", "", text, flags=re.S)
    return re.sub(r"\n{3,}", "\n\n", text)


# Maps section name -> (DEFAULT_ constant). Order matters only for tidiness.
_SECTION_DEFAULTS = {
    "mission": DEFAULT_MISSION,
    "interaction": DEFAULT_INTERACTION,
    "wisdom": DEFAULT_WISDOM,
}


def _load_prompt_sections() -> dict:
    """Return the current per-section overrides dict (cached by mtime)."""
    try:
        mt = os.path.getmtime(_PROMPT_SECTIONS_PATH)
    except OSError:
        mt = None
    if mt != _prompt_sections_cache["mtime"]:
        _prompt_sections_cache["mtime"] = mt
        data = {}
        if mt is not None:
            try:
                with open(_PROMPT_SECTIONS_PATH, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    # Keep only known sections with non-empty string values.
                    for name in _SECTION_DEFAULTS:
                        val = loaded.get(name)
                        if isinstance(val, str) and val.strip():
                            data[name] = val
            except (OSError, ValueError):
                data = {}
        _prompt_sections_cache["data"] = data
    return _prompt_sections_cache["data"]


def get_prompt_section(name: str) -> str:
    """Current text for 'mission'|'interaction'|'wisdom' (override if set)."""
    if name not in _SECTION_DEFAULTS:
        raise KeyError(f"unknown prompt section: {name!r}")
    override = _load_prompt_sections().get(name)
    return override if isinstance(override, str) and override.strip() \
        else get_prompt_section_default(name)


def get_prompt_section_default(name: str) -> str:
    """The DEFAULT_ constant for a section (for GUI 'revert to default')."""
    if name not in _SECTION_DEFAULTS:
        raise KeyError(f"unknown prompt section: {name!r}")
    if not _ADVICE and name in ("mission", "wisdom"):
        return ""
    return _render_tips(_SECTION_DEFAULTS[name], _ADVICE)


def set_prompt_section(name: str, text: "str | None") -> None:
    """Set (or clear) a section override in prompt_sections.json.

    text=None or empty/whitespace REMOVES the override (revert to default).
    Robust if the file does not exist or is unreadable. The driver picks up the
    change automatically on the next turn via the mtime cache.
    """
    if name not in _SECTION_DEFAULTS:
        raise KeyError(f"unknown prompt section: {name!r}")
    # Read whatever is currently on disk (ignore corruption).
    data = {}
    try:
        with open(_PROMPT_SECTIONS_PATH, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}
    if text is None or not str(text).strip():
        data.pop(name, None)
    else:
        data[name] = str(text).strip()
    try:
        if data:
            with open(_PROMPT_SECTIONS_PATH, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
        else:
            # Nothing left to override - remove the file entirely.
            try:
                os.remove(_PROMPT_SECTIONS_PATH)
            except OSError:
                pass
    except OSError:
        pass
    # Invalidate cache so the change is visible immediately.
    _prompt_sections_cache["mtime"] = _FORCE_RELOAD


# Whether the driver may add advice of its own (warnings, tips, "try X instead")
# to what the model reads. Off with --no-guards: the model then gets the state of
# the game, its own memory, and what its actions did - not what to do about it.
_ADVICE = True


def _tip(text: str) -> str:
    """Advice, as opposed to fact: dropped when advice is off."""
    return text if _ADVICE else ""


# Advice in the engine's own messages (llm/agent.cc): what follows the fact.
_ENGINE_ADVICE = re.compile(
    r"(?: Do NOT repeat this goto\. Instead:.*"
    r"| Try a nearer point on the way .*"
    r"| Try 'unlock' \(uses a key.*"
    r"| Walk closer first: goto tile .*"
    r"| goto tile \(.*?\) first, then use\."
    r"| Find the right key \(on the ground.*"
    r"| \(stand next to the well.*"
    r"| - stand (?:right )?next to .*"
    r"| A nearby owner/guard who saw it.*"
    r"| If a nearby owner/guard witnessed it.*)$", re.S)


def _plain_result(result):
    """With advice off, keep the fact in the engine's message and drop the rest."""
    if not _ADVICE and isinstance(result, dict):
        for k in ("error", "warning"):
            if isinstance(result.get(k), str):
                result[k] = _ENGINE_ADVICE.sub("", result[k])
    return result


# What can be done while somebody is talking to you.
_TALK_TOOLS = {"answer", "set_number", "continue", "recall", "quests"}
# State fields that mean something only then; and those that always do.
_TALK_FIELDS = {"conversation_in_progress", "conversation_active", "number_question",
                "npc_text", "answers", "conversation_options", "my_notes_on_them",
                "not_yet_asked_this_npc"}
_BOTH_FIELDS = {"alert", "operator_hints", "player", "time_of_day", "party"}


def _entries(body: str) -> list:
    """Split a section into its entries: a line indented by two spaces starts one."""
    return re.split(r"\n(?=  \S)", body)


def prompt_for_state(state) -> str:
    """The fixed instructions, less the tools and fields that can't apply now:
    in a talk only the talking ones, and out of one those for the world."""
    prompt = get_effective_system_prompt()
    if not isinstance(state, dict):
        return prompt
    talk = bool(state.get("conversation_in_progress"))
    carrying = " ".join(str(c if isinstance(c, str) else (c or {}).get("name", ""))
                        for c in (state.get("player") or {}).get("carrying") or []).lower()
    things = " ".join(str(o.get("name")) for o in
                      (state.get("objects") or []) + (state.get("doors") or [])).lower()
    skip = {"set_number", "answer", "continue"}
    if not (state.get("in_combat")
            or any(n.get("hostile") for n in state.get("nearby") or [])):
        skip.add("set_combat_mode")
    if not (state.get("player") or {}).get("spells"):
        skip.add("cast")
    if "key" not in carrying and "locked" not in things:
        skip.add("unlock")
    if not state.get("gump_open"):
        skip.add("close")
    if "bandage" not in carrying:
        skip.add("heal")
    out = []
    for part in re.split(r"(?m)^(?=# )", prompt):
        if part.startswith("# TOOLS"):
            kept = []
            for e in _entries(part):
                m = re.match(r"  (\w+)\s+- ", e)
                if m and ((m.group(1) not in _TALK_TOOLS) if talk else (m.group(1) in skip)):
                    continue
                kept.append(e)
            part = "\n".join(kept).rstrip() + "\n\n"
            part = part.replace("(the complete list of things you can do - nothing else is possible)",
                                "(everything you can do right now)")
        elif part.startswith("# STATE SCHEMA"):
            kept = []
            for e in _entries(part):
                m = re.match(r"  (\w+)\b", e)
                f = m.group(1) if m else ""
                if f and f not in _BOTH_FIELDS and (f in _TALK_FIELDS) != talk:
                    continue
                kept.append(e)
            part = "\n".join(kept).rstrip() + "\n\n"
        elif part.startswith("# GAME MECHANICS: THE WORLD") and talk:
            continue
        elif part.startswith("# GAME MECHANICS: CONVERSATIONS") and not talk:
            continue
        out.append(part)
    return "".join(out)


def get_effective_system_prompt() -> str:
    """SYSTEM_PROMPT with any live per-section overrides applied, then any
    operator guidance from prompt_extra.txt appended (both live)."""
    # 1) Apply per-section overrides by substituting each section's DEFAULT_
    #    text (which appears exactly once) with its override. With no overrides
    #    present this is a no-op, so the result is byte-identical to SYSTEM_PROMPT.
    prompt = SYSTEM_PROMPT
    overrides = _load_prompt_sections()
    for name, default_text in _SECTION_DEFAULTS.items():
        override = overrides.get(name)
        if isinstance(override, str) and override.strip():
            prompt = prompt.replace(default_text, override, 1)
        elif not _ADVICE and name in ("mission", "wisdom"):
            prompt = prompt.replace(default_text, "", 1)
    prompt = _render_tips(prompt, _ADVICE)

    # 2) Append operator guidance from prompt_extra.txt (unchanged behavior).
    try:
        mt = os.path.getmtime(_PROMPT_EXTRA_PATH)
    except OSError:
        mt = None
    if mt != _prompt_extra_cache["mtime"]:
        _prompt_extra_cache["mtime"] = mt
        try:
            _prompt_extra_cache["text"] = (
                open(_PROMPT_EXTRA_PATH, encoding="utf-8").read().strip()
                if mt is not None else "")
        except OSError:
            _prompt_extra_cache["text"] = ""
    extra = _prompt_extra_cache["text"]
    if extra:
        return (prompt
                + "\n\n# OPERATOR GUIDANCE (added live - honor these)\n" + extra)
    return prompt


def _action_phrase(action) -> str:
    """Render an action dict as a short human-readable phrase for the GUI turn
    log (the raw JSON + result is noise there; the LLM still gets the result
    in-game). E.g. {'type':'goto','name':'stables'} -> 'goto stables'."""
    if not isinstance(action, dict):
        return str(action)
    t = action.get("type", "?")
    # Some models double-nest ({"type":"action","action":"move",...}) or wrap a
    # target ({"target":{"x":..,"y":..}}). Normalize common cases so the Action
    # column shows a phrase, not a raw dict.
    if t in ("action", "tool", "command") and isinstance(action.get("action"), str):
        t = action["action"]
    _tgt = action.get("target")
    if isinstance(_tgt, dict) and action.get("tx") is None:
        if _tgt.get("x") is not None:
            action = dict(action, tx=_tgt.get("x"), ty=_tgt.get("y"))
        elif _tgt.get("name"):
            action = dict(action, name=_tgt.get("name"))
    if t == "move":
        return f"move {action.get('dir', '')}".strip()
    if t == "goto":
        if action.get("name"):
            return f"goto {action['name']}"
        if action.get("tx") is not None:
            z = action.get("tz")
            return f"goto ({action.get('tx')},{action.get('ty')}" + (f",z{z})" if z is not None else ")")
        return "goto"
    if t == "talk":
        return f"talk to {action.get('name', '?')}"
    if t == "answer":
        return (f"say \"{action['text']}\"" if action.get("text")
                else f"answer #{action.get('index', '?')}")
    if t in ("take", "pickup", "use", "equip", "unequip", "drop", "attack"):
        return f"{t} {action.get('name', '')}".strip()
    if t == "give":
        return f"give {action.get('item', '')} to {action.get('to', 'someone')}".strip()
    if t == "set_number":
        return f"set number {action.get('value', '')}"
    # search/open/close/read/unlock/continue/dismiss/wait/look/map/recall/etc.
    _n = action.get("name")
    return f"{t} {_n}" if _n else t


def _party_sheets(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Everybody's page for the inspector's tabs, the Avatar first: the numbers
    as label/value pairs, what they wear, what they carry."""
    members = {m.get("name"): m for m in state.get("party_members") or []}
    player = state.get("player") or {}
    out = []
    for i, sh in enumerate(state.get("sheets") or []):
        st, who = sh.get("stats") or {}, player if i == 0 else members.get(sh.get("name")) or {}
        rows = [["Level", f"{st.get('level')} ({st.get('experience')} experience)"],
                ["HP", f"{st.get('hp')}/{st.get('strength')}"],
                ["Strength", st.get("strength")], ["Dexterity", st.get("dexterity")],
                ["Intelligence", st.get("intelligence")], ["Combat", st.get("combat")],
                ["Magic", st.get("magic")], ["Mana", st.get("mana")],
                ["Training points", st.get("training_points")], ["Food", st.get("food")]]
        if who.get("fights_with"):
            rows.append(["Fights with", _weapon(who["fights_with"])])
        if _spare_weapons(who):
            rows.append(["Other weapons", "; ".join(_spare_weapons(who))])
        if who.get("fights") or (i == 0 and state.get("fights")):
            rows.append(["Combat mode", who.get("fights") or state["fights"]])
        if i == 0:
            rows.append(["Gold (party)", player.get("gold")])
        out.append({"name": "Avatar" if i == 0 else sh.get("name") or "?", "stats": rows,
                    "worn": sh.get("worn") or {}, "has_pack": bool(sh.get("has_pack")),
                    "carried": sh.get("carried") or []})
    return out


def _dir_word(dx: int, dy: int) -> str:
    """Compass word for a tile delta (north = -y). '' if on top of it."""
    ns = "north" if dy < 0 else ("south" if dy > 0 else "")
    ew = "east" if dx > 0 else ("west" if dx < 0 else "")
    if (dx or dy) and abs(dy) >= 3 * abs(dx):
        ew = ""
    elif (dx or dy) and abs(dx) >= 3 * abs(dy):
        ns = ""
    return (ns + ew) or "right here"


# How close (Chebyshev tiles) to a remembered place's tile counts as being
# there. Deliberately small: a place is one tile (often the centroid of what
# identified it), and a bigger radius around a building can't tell inside from
# outside - a 10-tile radius left the agent "already at the stables" while
# standing outside its closed door, converting every goto into a no-op look.
_ARRIVAL_RADIUS = 2

# Height of one storey in lift units (Exult's floor = lift / 5). Anything less
# is standing on straw, a step or a floorboard - NOT "up high". Calling tz 1
# "on a wall-top" sent the model into 40 turns of trying to descend while it
# stood on the key it had just walked to.
_STOREY = 5


# Mass nouns / already-plural that read wrong with "A " (a hay -> just "hay").
_NO_ARTICLE = ("hay", "straw", "water", "gold", "grass", "sand", "equipment",
               "furniture", "clothing", "food")


def _article(name: str) -> str:
    """Return the object phrase with a correct article: 'a chest', 'an anvil',
    'hay' (mass noun, no article)."""
    low = name.lower()
    if any(low == m or low.startswith(m + " ") or low.endswith(" " + m)
           for m in _NO_ARTICLE):
        return name
    art = "an" if low[:1] in "aeiou" else "a"
    return f"{art} {name}"


def _tile_groups(tiles) -> list:
    """Split tiles into groups lying close together, the biggest first, each as
    (how many, one far end, the other far end)."""
    left = {tuple(s) for s in (tiles or []) if len(s) == 2}
    groups = []
    while left:
        todo, grp = [left.pop()], []
        while todo:
            x, y = todo.pop()
            grp.append((x, y))
            near = {s for s in left if max(abs(s[0] - x), abs(s[1] - y)) <= 4}
            left -= near
            todo.extend(near)
        a, b = max(((p, q) for p in grp for q in grp),
                   key=lambda e: max(abs(e[0][0] - e[1][0]), abs(e[0][1] - e[1][1])))
        groups.append((len(grp), *sorted((a, b), key=lambda p: (p[1], p[0]))))
    return sorted(groups, key=lambda g: -g[0])


def _blood_view(state: dict) -> str:
    """Where the blood and the prints left in it are, in words: a person sees at
    a glance how much there is and where a trail runs. "" if there is none."""
    out = []
    blood = _tile_groups(state.get("blood"))[:3]
    if blood:
        out.append("There is blood on the ground: " + "; ".join(
            f"{n} patches between ({a[0]},{a[1]}) and ({b[0]},{b[1]})" if n > 1
            else f"a patch at ({a[0]},{a[1]})" for n, a, b in blood) + ".")
    doors = state.get("doors") or []
    pp = state.get("player") or {}
    for n, a, b in _tile_groups(state.get("bloody_footprints"))[:3]:
        if n < 2:
            continue
        ends = []
        for e in (a, b):
            at_door = any(max(abs(pp.get("tx", 0) + d.get("dx", 99) - e[0]),
                              abs(pp.get("ty", 0) + d.get("dy", 99) - e[1])) <= 3
                          for d in doors)
            ends.append(f"({e[0]},{e[1]})" + (" at a door" if at_door else ""))
        out.append(f"Bloody footprints ({n}) run between {ends[0]} and {ends[1]}.")
    return " ".join(out)


def describe_room(state: dict, place: str = "") -> str:
    """Translate the visual environment into Zork-style prose, which LLMs read
    far more fluently than a flat coordinate table. Composes: where you are,
    the people present, and the notable/ACTIONABLE objects with their state
    (a door 'to the west, closed'; a body 'to the south, searchable'). Grounded
    entirely in real state fields (name, dx/dy, closed/body/container/owned/
    town_exit) - it never invents anything. Scenery is de-prioritized in favor
    of things you can act on. Returns a short paragraph.
    """
    p = state.get("player") or {}
    px, py = p.get("tx", 0), p.get("ty", 0)
    objs = state.get("objects") or []
    nearby = state.get("nearby") or []
    doors = state.get("doors") or []
    sentences: list = []

    # 1) Where you are.
    if place:
        sentences.append(f"You are in {place}.")
    elif (p.get("tz", 0) or 0) >= _STOREY:
        sentences.append("You are up high, on a wall-top or upper floor.")
    elif state.get("indoors") is False:
        # Say it outright: with only "You look around." the model kept trying
        # to "leave the building" while standing in the street.
        sentences.append("You are OUTDOORS, in the open - not inside any building.")
    elif state.get("indoors"):
        sentences.append("You are indoors, under a roof.")
    else:
        sentences.append("You are outdoors." if not objs else "You look around.")

    def near(it, r=10):
        return abs(it.get("dx", 99)) + abs(it.get("dy", 99)) <= r

    # 2) People (living, non-party first).
    people = [n for n in nearby if n.get("name") and not n.get("dead")
              and not n.get("in_party") and near(n, 12)]
    people.sort(key=lambda n: abs(n.get("dx", 0)) + abs(n.get("dy", 0)))
    for n in people[:3]:
        d = _dir_word(n.get("dx", 0), n.get("dy", 0))
        cond = ""
        if n.get("condition") == "sleeping":
            cond = ", asleep"
        sentences.append(f"{n['name'].capitalize()} is to the {d}{cond}."
                         if d != "right here" else f"{n['name'].capitalize()} is right beside you.")

    # 3) Actionable objects: doors, bodies, containers, town exits, loose items.
    #    De-dup by name+dir so repeated scenery (walls) doesn't flood.
    seen_desc = set()
    def add_obj(desc):
        if desc not in seen_desc:
            seen_desc.add(desc)
            sentences.append(desc)

    # doors (from the dedicated doors list, which carries 'closed')
    for dr in sorted(doors, key=lambda d: abs(d.get("dx", 0)) + abs(d.get("dy", 0)))[:2]:
        if near(dr, 8):
            d = _dir_word(dr.get("dx", 0), dr.get("dy", 0))
            st = _door_state(dr)
            add_obj(f"A door leads {d}; it is {st}.")

    bodies = [o for o in objs if o.get("body") and near(o, 10)]
    for o in sorted(bodies, key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))[:2]:
        d = _dir_word(o.get("dx", 0), o.get("dy", 0))
        add_obj(f"{_article(o.get('name','body')).capitalize()} lies to the {d} - it can be searched.")

    # Non-lootable corpses / staged remains: describe them as a SCENE to observe,
    # not a container - so the model examines with 'look' and does not loop
    # trying to open/loot something with nothing in it.
    corpses = [o for o in objs if o.get("corpse") and near(o, 10)]
    for o in sorted(corpses, key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))[:2]:
        d = _dir_word(o.get("dx", 0), o.get("dy", 0))
        add_obj(f"{_article(o.get('name','remains')).capitalize()} is to the {d} - "
                "part of the scene; there is nothing to loot here"
                + _tip(" ('look' to examine)") + ".")

    containers = [o for o in objs if o.get("container") and not o.get("body") and near(o, 8)]
    for o in sorted(containers, key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))[:2]:
        d = _dir_word(o.get("dx", 0), o.get("dy", 0))
        own = " (owned - taking is theft)" if o.get("owned") else ""
        add_obj(f"{_article(o.get('name','container')).capitalize()} sits to the {d}{own}.")

    exits = [o for o in objs if o.get("town_exit") and near(o, 16)]
    for o in sorted(exits, key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))[:2]:
        d = _dir_word(o.get("dx", 0), o.get("dy", 0))
        add_obj(f"A way out of town lies to the {d}.")

    # What works something else: told however far in view, since it is easily
    # overlooked (the gate it opens looks like a wall until then).
    for o in sorted((o for o in objs if _is_switch(o.get("name"))),
                    key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))[:4]:
        add_obj(f"There is {_article(o['name'])} at ({p.get('tx', 0) + o.get('dx', 0)},"
                f"{p.get('ty', 0) + o.get('dy', 0)}), to the "
                f"{_dir_word(o.get('dx', 0), o.get('dy', 0))}: it can be used.")

    # A couple of loose items worth grabbing (not owned, not scenery-ish).
    _scenery = ("wall", "tree", "fence", "roof", "floor", "window", "shutters",
                "curtain", "grass", "post", "pillar", "door")
    items = [o for o in objs if near(o, 8) and not o.get("owned")
             and not o.get("body") and not o.get("container")
             and not _is_switch(o.get("name"))
             and o.get("name") != "blood"    # told separately, all of it
             and o.get("name") and not any(s in o.get("name", "").lower() for s in _scenery)]
    for o in sorted(items, key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))[:3]:
        d = _dir_word(o.get("dx", 0), o.get("dy", 0))
        add_obj(f"{_article(o['name']).capitalize()} is to the {d}.")

    blood = _blood_view(state)
    if blood:
        sentences.append(blood)

    # _dir_word() gives "right here" for your own tile; "to the right here"
    # reads like a direction.
    return " ".join(sentences).replace(" to the right here", " right here, at your feet")


def _is_switch(name) -> bool:
    """A lever, switch, button or winch: it works something else."""
    return bool(set(re.findall(r"[a-z]+", str(name or "").lower()))
                & {"lever", "switch", "button", "winch"})


def _what_moved(before: dict, after: dict) -> str:
    """What stands elsewhere, or is gone, between two looks from one spot: the
    gate that a lever opened. The lever itself looking the same means nothing."""
    ends = [((st.get("player") or {}).get("tx", 0), (st.get("player") or {}).get("ty", 0))
            for st in (before, after)]

    def things(st):
        p = st.get("player") or {}
        got = {}
        for k in ("objects", "doors"):
            for o in st.get(k) or []:
                if o.get("name") and not _is_switch(o["name"]):
                    t = (p.get("tx", 0) + o.get("dx", 0), p.get("ty", 0) + o.get("dy", 0))
                    # We may have stepped up to the lever: what only came into
                    # or went out of range by that has not moved.
                    if all(max(abs(t[0] - x), abs(t[1] - y)) <= 9 for x, y in ends):
                        got[(o["name"], t)] = bool(o.get("closed"))
        return got
    a, b = things(before), things(after)
    out = [f"{n} at ({t[0]},{t[1]}) is there now" for n, t in b if (n, t) not in a]
    out += [f"{n} at ({t[0]},{t[1]}) is gone" for n, t in a if (n, t) not in b]
    out += [f"{n} at ({t[0]},{t[1]}) is now {'closed' if c else 'open'}"
            for (n, t), c in b.items() if (n, t) in a and a[(n, t)] != c]
    return "; ".join(out[:6])


def _reachable_offsets(state: dict):
    """(dx,dy) offsets the avatar can walk to, from the engine grid's flood
    fill ('.' cells; a closed door stops it). None if there's no grid."""
    rows = (state.get("grid") or "").split("\n") if state else []
    if not rows or not rows[0]:
        return None
    ry, rx = len(rows) // 2, len(rows[0]) // 2
    return {(x - rx, y - ry) for y, row in enumerate(rows)
            for x, ch in enumerate(row) if ch in ".@!"}


def _building_youre_in(state: dict, kb) -> str:
    """The known building you're inside, or "". Uses the engine's "indoors"
    (a roof overhead - how Exult decides to hide roofs), so standing just
    outside a door never counts. A building is remembered as one tile, so pick
    the nearest known building within a building's size of you."""
    if not state.get("indoors") or kb is None:
        return ""
    pp = state.get("player") or {}
    px, py = pp.get("tx", 0), pp.get("ty", 0)
    best = None
    for r in kb.places.values():
        if (r.get("kind") or "").lower() not in ("building", "home", "shop",
                                                   "temple", "inn"):
            continue
        if r.get("tx") is None or not r.get("name"):
            continue
        d = max(abs(r["tx"] - px), abs(r["ty"] - py))
        if d <= 15 and (best is None or d < best[0]):
            best = (d, r["name"])
    return best[1] if best else ""


def _in_your_space(it: dict, reach) -> bool:
    """True if the object sits in the space you can walk to: its tile, or a
    tile next to it, is reachable. Hay behind a closed door or a wall is not."""
    if reach is None:
        return True
    dx, dy = it.get("dx", 99), it.get("dy", 99)
    return any((dx + i, dy + j) in reach for i in (-1, 0, 1) for j in (-1, 0, 1))


def _recognize_place(objects: list, nearby: list, state: dict = None) -> str:
    """Give the LLM the 'sense of place' a human gets at a glance. The engine
    sends a flat object list with coordinates but no synthesis, so the model
    can't tell it is standing IN a stable (hay, stalls, pitchfork, a horse) vs
    a house (bed, table, hearth). Detect signature object/creature clusters
    among what is CLOSE (within ~8 tiles) and name the location, so the agent
    knows it has arrived and can stop re-navigating to a place it is already in.
    Returns a short phrase like "the STABLES" or "a dwelling", or "" if unclear.
    """
    # Only what's in the space you can walk to, so standing OUTSIDE a closed
    # stable door (hay 5 tiles away, through the wall) isn't "in the stables".
    reach = _reachable_offsets(state) if state else None

    def close(items):
        names = []
        for it in items or []:
            if (abs(it.get("dx", 99)) + abs(it.get("dy", 99)) <= 8
                    and _in_your_space(it, reach)):
                nm = (it.get("name") or "").lower()
                if nm:
                    names.append(nm)
        return names
    names = close(objects) + close(nearby)
    blob = " ".join(names)
    def has(*words):
        return sum(1 for w in words if w in blob)
    # Signature clusters (need >=2 signals to avoid false positives).
    # Smithy first: it has horseshoes and a water trough too, and was being
    # called "the STABLES".
    if has("anvil", "forge", "bellows", "tongs", "smith", "furnace", "firepit",
           "sword blank") >= 2:
        return "a SMITHY / forge (anvil/tongs/forge)"
    if (has("hay", "stall", "pitchfork", "trough", "horseshoe", "horse", "manger") >= 2
            and (has("hay", "stall", "manger") >= 1 or "horse" in names)):
        return "the STABLES (hay/stalls/horse tack around you)"
    if has("altar", "pew", "candelabra", "shrine", "reliquary") >= 2:
        return "a TEMPLE / shrine"
    if has("counter", "barrel", "keg", "mug", "tankard", "bottle", "bar") >= 2:
        return "a TAVERN / inn (bar, kegs, mugs)"
    if has("easel", "artist", "paint", "canvas") >= 2:
        return "an ARTIST'S studio"
    if has("bookshelf", "book", "scroll", "desk", "lectern") >= 3:
        return "a LIBRARY / study"
    # A table and a chair alone are any inn, shop or council room.
    if (has("bed", "table", "chair", "hearth", "chest", "cupboard", "shelf") >= 2
            and has("bed", "hearth", "cupboard")):
        return "a DWELLING (a home/room)"
    return ""


# Kept even when they sit inside a building you're outside of: you can see a
# door, a sign or a stair from the street.
_SEEN_FROM_OUTSIDE = ("door", "sign", "gate", "stair", "ladder", "portcullis")


# Tiles from the avatar to the edge of the game view (512x384 at 8 pixels a tile).
_SCREEN_X, _SCREEN_Y = 32, 24


def _tell_hazards(state: dict):
    """Caltrops, fire and the like in sight: what, where the nearest lie."""
    p = state.get("player") or {}
    px, py = p.get("tx", 0), p.get("ty", 0)
    out = []
    for name, tiles in (state.get("hazards") or {}).items():
        near = sorted((tuple(t) for t in tiles), key=lambda t: max(abs(t[0] - px), abs(t[1] - py)))
        if near:
            out.append(f"{name} on {len(near)} tile{'s' if len(near) > 1 else ''}, nearest "
                       + " ".join(f"({x},{y})" for x, y in near[:4])
                       + ": hurts whoever steps there")
    return out or None


def _tell_blows(blows: list, me=None) -> list:
    """Who struck whom since the last turn: "Iolo hit fighter 3 times for 14 and
    killed them". Several of one name can't be told apart, so they are counted."""
    def nm(n):
        return "you" if n and n in (me, "Avatar") else n
    told, out = {}, []
    for b in blows:
        if b.get("result") == "fizzled":
            who = nm(b.get("who") or "someone")
            out.append(("YOUR" if who == "you" else who + "'s") + " SPELL FAILED: nothing came of it")
            continue
        k = (nm(b.get("who") or ""), nm(b.get("whom") or "someone"))
        t = told.setdefault(k, {"n": 0, "points": 0, "killed": 0, "knocked out": 0,
                                "missed": 0, "stopped": 0, "at": [], "cause": set()})
        if not k[0] and b.get("cause"):
            t["cause"].add(b["cause"])
        if not k[0] and b.get("tx") is not None and (b["tx"], b["ty"]) not in t["at"]:
            t["at"].append((b["tx"], b["ty"]))      # where the trap or fire was
        t["n"] += b.get("result") not in ("missed", "stopped")
        t["points"] += max(0, b.get("points", 0))
        if b.get("result") in t:
            t[b["result"]] += 1
    for (who, whom), t in told.items():
        bits = []
        if t["n"]:
            bits.append((f"{who} hit {whom}" if who else f"{whom} lost health")
                        + (f" {t['n']} times" if t["n"] > 1 else "") + f" for {t['points']}"
                        + (f" - {' and '.join(sorted(t['cause']))}, at " if t["cause"] else
                           " - nobody struck: a trap, fire or sickness, at " if t["at"] else "")
                        + ("" if not t["at"] else
                           " ".join(f"({x},{y})" for x, y in t["at"][:3])))
        elif who:
            bits.append(f"{who} struck at {whom}")
        if t["missed"]:
            bits.append(f"missed {t['missed']}x")
        if t["stopped"]:
            bits.append(f"armour stopped {t['stopped']}")
        for e in ("knocked out", "killed"):
            if t[e]:     # of nameless ones there may be several
                bits.append(f"{e} {whom if whom == 'you' or whom[:1].isupper() else t[e]}".upper())
        out.append(", ".join(bits))
    return out


def _apply_perception(state: dict, kb, session: "dict | None" = None) -> None:
    """Trim the raw observation to what a person at the screen would perceive.
    Done once, right after observing, so the prompt, 'look', place memory and
    recognition all work from the same picture.

      * Things inside a building you are NOT in, that you couldn't walk to, are
        hidden (the game draws a roof over them). The engine lists everything
        in radius, so the agent "saw" a dagger on a table 17 tiles away through
        two walls and nothing of the street it stood on.
      * Window shutters are dropped: "open shutters" read as a way through.
      * Overheard speech gets the speaker's direction and distance.
      * An NPC the game has renamed (peasant -> Petre once met) is the same
        person: merge the two memory records, keyed on the NPC's number.
    """
    if not isinstance(state, dict) or not state.get("player"):
        return
    pp = state["player"]
    px, py = pp.get("tx", 0), pp.get("ty", 0)
    reach = _reachable_offsets(state)
    here = None
    if kb is not None and state.get("indoors"):
        try:
            here = kb.building_at(px, py)
        except Exception:
            here = None
    kept = []
    for o in state.get("objects") or []:
        low = (o.get("name") or "").lower()
        if "shutter" in low:
            continue
        if (kb is not None and reach is not None
                and not any(w in low for w in _SEEN_FROM_OUTSIDE)):
            try:
                b = kb.building_at(px + o.get("dx", 0), py + o.get("dy", 0))
            except Exception:
                b = None
            if b is not None and b is not here and not _in_your_space(o, reach):
                continue
        if o.get("contents") and kb is not None:
            # What is inside a closed chest is not visible: the engine listed
            # a locked chest's contents from the floor below. Only containers
            # we have opened ourselves show theirs.
            _key = (px + o.get("dx", 0), py + o.get("dy", 0))
            if _key not in getattr(kb, "opened_containers", ()):
                o = {k: v for k, v in o.items() if k != "contents"}
        kept.append(o)
    if "objects" in state:
        state["objects"] = kept

    # Speech is text over the speaker's head, so it only reaches the player from
    # on screen. The engine reports it from anywhere on the loaded map: the agent
    # "heard" a tavern 130 tiles off, and who was in it.
    # Everything said since the last turn, not only what is still on screen: a
    # hungry companion's "When do we eat?" was shown and gone while we walked.
    _all = state.pop("heard", None)
    if _all is not None and session is not None:
        _last = max([a.get("seq", 0) for a in _all], default=0)
        _upto = session.get("heard_upto")
        session["heard_upto"] = _last
        if _upto is not None and _upto <= _last:
            state["ambient_speech"] = [a for a in _all if a.get("seq", 0) > _upto]
    # Enemies in sight, nearest first, and whether they have come closer.
    _foes, _now = [], {}
    for n in state.get("nearby") or []:
        if n.get("in_party") or n.get("dead") or not (n.get("hostile") or n.get("attacking")):
            continue
        if abs(n.get("dx", 99)) > _SCREEN_X or abs(n.get("dy", 99)) > _SCREEN_Y:
            continue
        d = max(abs(n["dx"]), abs(n["dy"]))
        _was = ((session or {}).get("foes_told") or {}).get(n.get("id"))
        _now[n.get("id")] = d
        _foes.append(f"{n.get('name')} {_compass(n['dx'], n['dy']).split()[0]} {d}"
                     + (f" (was {_was} away)" if _was is not None and _was != d else "")
                     + (f", attacking {n['attacking']}" if n.get("attacking") else "")
                     + (f", {n['condition']}" if n.get("condition") not in (None, "hostile") else "")
                     + (", a fierce kind but attacking nobody" if _only_fierce(n) else "")
                     + (", no way between you: rock, wall or water" if n.get("no_way") else ""))
    if _foes:
        state["enemies"] = _foes
        if not state.get("in_combat") and any(", attacking" in f and ", no way" not in f for f in _foes):
            state["standing_by"] = ("You are NOT in combat mode: none of you strikes back. "
                                    '"attack" a foe, or "combat", and the whole party fights.')
    # And whose health changed since you were last told.
    _hp = {"you": (state.get("player") or {}).get("hp")}
    for m in state.get("party_members") or []:
        _hp[m.get("name")] = m.get("hp")
    _hurt = [f"{w} {o} -> {_hp[w]}" for w, o in ((session or {}).get("hp_told") or {}).items()
             if isinstance(o, int) and isinstance(_hp.get(w), int) and _hp[w] != o]
    if _hurt:
        state["health_changed"] = _hurt
    if session is not None:
        session["_tell"] = {"hp_told": _hp, "foes_told": _now,
                            "trouble_told": _trouble(state)}
    # Blows struck since the last turn, summed up: without them a fight is only
    # people vanishing, and nobody can tell whether friend or stranger won it.
    _blows = state.pop("blows", None)
    if _blows is not None and session is not None:
        _last = max([b.get("seq", 0) for b in _blows], default=0)
        _upto = session.get("blows_upto")
        session["blows_upto"] = _last
        if _upto is not None and _upto <= _last:
            session.setdefault("blows_unshown", []).extend(
                b for b in _blows if b.get("seq", 0) > _upto
                and abs(b.get("dx", 0)) <= _SCREEN_X and abs(b.get("dy", 0)) <= _SCREEN_Y)
        if session.get("blows_unshown"):
            state["fight"] = _tell_blows(session["blows_unshown"],
                                         (state.get("player") or {}).get("name"))
    # Music that started since the last turn: the bare change, nothing read into it.
    _music = state.pop("music", None)
    if _music is not None and session is not None:
        _last = max([m.get("seq", 0) for m in _music], default=0)
        _upto = session.get("music_upto")
        session["music_upto"] = _last
        if _upto is not None and _upto <= _last:
            session.setdefault("music_unshown", []).extend(
                f"track {m.get('track')}" + (f" ({m['name']})" if m.get("name") else "")
                + f" began at ({m.get('tx')},{m.get('ty')})"
                for m in _music if m.get("seq", 0) > _upto)
        if session.get("music_unshown"):
            state["music_changed"] = session["music_unshown"][-6:]
    # The party was moved at a stroke since the last turn: the screen jumps.
    _tp = state.pop("teleported", None) or {}
    if session is not None:
        _upto = session.get("teleports_upto")
        session["teleports_upto"] = _tp.get("seq", 0)
        if _upto is not None and _tp.get("seq", 0) > _upto:
            session["teleport_unshown"] = (
                f"from ({_tp['from_tx']},{_tp['from_ty']}) you were suddenly moved to "
                f"({_tp['tx']},{_tp['ty']}), all of you, in one instant")
        if session.get("teleport_unshown"):
            state["teleported"] = session["teleport_unshown"]
    # What was said while no prompt went out (a page of speech clicked through).
    heard = []
    for a in ((session or {}).get("heard_unshown") or []) + (state.get("ambient_speech") or []):
        if isinstance(a, dict) and a.get("dx") is not None and "from" not in a:
            dx, dy = a.pop("dx"), a.pop("dy", 0)
            a.pop("seq", None)
            a["said"] = str(a.get("said") or "").strip(" @")   # the game's quote marks
            if abs(dx) > _SCREEN_X or abs(dy) > _SCREEN_Y:
                continue
            a["from"] = (_compass(dx, dy) + " tiles away" if dx or dy else "yourself")
        same = next((h for h in heard if (h.get("who"), h.get("said"))
                     == (a.get("who"), a.get("said"))), None)
        if same is None:
            heard.append(dict(a))
        else:
            same["times"] = same.get("times", 1) + a.get("times", 1)
    if "ambient_speech" in state or heard:
        state["ambient_speech"] = heard[-12:]
        if session is not None:
            session["heard_unshown"] = heard[-12:]

    # Writing that came up only after the read had been answered, because someone
    # spoke first: it belongs to the read all the same.
    late = state.get("late_read")
    if isinstance(late, dict) and session is not None:
        seen = session.get("late_read_seen")
        session["late_read_seen"] = late.get("count")
        if late.get("text") and seen is not None and late.get("count") != seen:
            if late.get("target") == "view":
                session["last_look"] = ("You were shown another place, far from here. In it, "
                                        "counted in tiles from its middle: " + late["text"])
                if kb is not None:
                    kb.note_read(f'saw a far-off place: {late["text"]}')
                print(f"[view] {late['text']}")
            else:
                session["last_look"] = f'The {late.get("target")} reads: "{late["text"]}"'
                if kb is not None:
                    kb.note_read(f'{late.get("target")} reads: "{late["text"]}"', (px, py))
                print(f"[read] {late.get('target')}: {late['text']!r} (after an interruption)")
    elif session is not None:
        session["late_read_seen"] = 0

    if kb is not None:
        ids = kb.npc_ids
        for n in state.get("nearby") or []:
            num, nm = n.get("num"), n.get("name")
            if not nm or not isinstance(num, int) or num <= 0:
                continue
            old = ids.get(str(num))
            # Same number, same person, so a new proper name is theirs: they told
            # us who they are ("shopkeeper" -> Owen, "Frank the Fox" -> Frank).
            if (old and old != nm and nm[:1].isupper()
                    and (kb.npcs.get(old) or {}).get("times_talked", 0) > 0):
                kb.merge_npc(old, nm)
                if session is not None and session.get("current_npc") == old:
                    session["current_npc"] = nm
                print(f"[npc] '{old}' is {nm} - merged their records")
            ids[str(num)] = nm


def _mark_opened_containers(state: dict, kb) -> None:
    """Remember the containers within arm's reach as opened (their contents
    may be shown from now on)."""
    if kb is None:
        return
    pp = state.get("player") or {}
    px, py = pp.get("tx", 0), pp.get("ty", 0)
    seen = getattr(kb, "opened_containers", None)
    if seen is None:
        seen = kb.opened_containers = set()
    for o in state.get("objects") or []:
        if (o.get("container") or o.get("body")) and \
                max(abs(o.get("dx", 99)), abs(o.get("dy", 99))) <= 3:
            seen.add((px + o.get("dx", 0), py + o.get("dy", 0)))


def _ways_out(state: dict, kb) -> str:
    """Exits and streets, in words: where this building's doors are, and where
    the paved street is and which way it runs. A person sees both at a glance;
    the agent had neither (it walked north along a shop wall three times with
    the door and the street right beside it to the east)."""
    pp = state.get("player") or {}
    px, py = pp.get("tx", 0), pp.get("ty", 0)
    out = []
    here = None
    if kb is not None and state.get("indoors"):
        try:
            here = kb.building_at(px, py)
        except Exception:
            here = None
    if here and here.get("doors"):
        seen_doors = state.get("doors") or []
        parts = []
        for d in sorted(here["doors"],
                        key=lambda d: abs(d[0] - px) + abs(d[1] - py))[:3]:
            dx, dy = d[0] - px, d[1] - py
            st = next(((_door_state(s) + _tip(" - 'open' it first") if s.get("closed") else "open")
                       for s in seen_doors
                       if abs(s.get("dx", 99) - dx) <= 1 and abs(s.get("dy", 99) - dy) <= 1),
                      "")
            n = max(abs(dx), abs(dy))
            parts.append(f"a door {n} tile{'s' if n != 1 else ''} to the "
                         f"{_dir_word(dx, dy)} at ({d[0]},{d[1]})"
                         + (f" [{st}]" if st else ""))
        out.append("You are inside a building. The way out: " + "; ".join(parts)
                   + "." + _tip(" Walls enclose the rest - goto a tile beyond the door to leave."))

    rows = (state.get("road_grid") or "").split("\n")
    if rows and rows[0]:
        ry, rx = len(rows) // 2, len(rows[0]) // 2
        road = {(x - rx, y - ry) for y, row in enumerate(rows)
                for x, ch in enumerate(row) if ch in "=-"}
        _dirt = sum(row.count("-") for row in rows) > sum(row.count("=") for row in rows)
        _street = "road" if _dirt else "paved street"
        # Swamp poisons whoever wades through it (seen live: the agent walked
        # due north off the road into one and only saw its health dropping).
        swamp = {(x - rx, y - ry) for y, row in enumerate(rows)
                 for x, ch in enumerate(row) if ch == "%"}
        if (0, 0) in swamp:
            out.append("You are STANDING IN A SWAMP: it poisons anyone wading "
                       "through without swamp boots" + _tip(" - get out of it") + ".")
        elif len(swamp) >= 6:
            _sw = min(swamp, key=lambda t: max(abs(t[0]), abs(t[1])))
            out.append(f"SWAMP lies {max(abs(_sw[0]), abs(_sw[1]))} tiles to the "
                       f"{_dir_word(*_sw)} (poisonous to wade through without "
                       "swamp boots" + _tip(" - go around it") + ").")
        reach = _reachable_offsets(state)
        if reach is not None:
            road &= reach          # the street you can actually walk to
        if here:                   # a cobbled floor indoors is not a street
            road = {(x, y) for (x, y) in road
                    if not (here["x0"] <= px + x <= here["x1"]
                            and here["y0"] <= py + y <= here["y1"])}
        if road:
            start = min(road, key=lambda t: (max(abs(t[0]), abs(t[1])), abs(t[0]) + abs(t[1])))
            comp, stack = {start}, [start]
            while stack:
                x, y = stack.pop()
                for i in (-1, 0, 1):
                    for j in (-1, 0, 1):
                        t = (x + i, y + j)
                        if t in road and t not in comp:
                            comp.add(t)
                            stack.append(t)
            if len(comp) >= 12:    # a real street, not a doorstep
                runs = [w for w, hit in (
                    ("north", any(y <= -ry + 1 for _, y in comp)),
                    ("east", any(x >= rx - 1 for x, _ in comp)),
                    ("south", any(y >= ry - 1 for _, y in comp)),
                    ("west", any(x <= -rx + 1 for x, _ in comp))) if hit]
                tail = (" It runs on to the " + " and ".join(
                            [", ".join(runs[:-1]), runs[-1]] if len(runs) > 1 else runs) + "."
                        if runs else " It ends within sight.")
                d0 = max(abs(start[0]), abs(start[1]))
                if d0 == 0 and not state.get("indoors"):
                    out.append(f"You are standing on a {_street}." + tail)
                elif d0 > 0:
                    out.append(f"A {_street} is {d0} tile{'s' if d0 != 1 else ''} to the "
                               f"{_dir_word(*start)} at ({px + start[0]},{py + start[1]})."
                               + tail)
                if len(out) and "street" in out[-1]:
                    out[-1] += _tip(" Streets link the town's buildings - follow them to get around.")
                elif len(out) and " road" in out[-1]:
                    out[-1] += _tip(" Roads run from town to town - follow one rather "
                                    "than cutting across country.")
    return " ".join(out)


def summarize_state(state: dict, kb: "KnowledgeBase | None" = None, last_look: str = "", alert: str = "", squeeze: int = 0) -> str:
    """Compact the observation to keep the prompt small and focused.

    `squeeze` is a context-pressure LEVEL that dynamically sizes the short-term
    (rolling) memory windows to USE the available context:
      -2 = huge room  .. 0 = default .. +3 = very tight.
    Negative levels EXPAND the windows (more recent dialogue/actions/objects
    kept in view) when the prompt is well under num_ctx; positive levels shrink
    them as the prompt approaches the limit. The durable structured memory
    (quests, places, hints, episodic summary) is always kept; only these verbose
    recent-context tiers grow/shrink. This makes short-term memory as large as
    the context budget comfortably allows."""
    # Window sizes per level (dialogue, actions, objects, nearby, places).
    # Index 0 in this list is the MOST expanded; the default (level 0) maps to
    # _EXPAND_BASE below so negative levels index earlier (bigger) rows.
    _TIERS = [
        (80, 24, 30, 14, 24),  # -2: huge room (big short-term memory)
        (50, 16, 20, 12, 18),  # -1: roomy+
        (30, 10, 14, 8, 12),   #  0: default
        (18, 8, 10, 8, 10),    # +1: trim
        (10, 6, 8, 6, 8),      # +2: tight
        (6, 4, 6, 5, 6),       # +3: very tight
    ]
    _EXPAND_BASE = 2  # list index that corresponds to squeeze level 0
    idx = max(0, min(_EXPAND_BASE + int(squeeze), len(_TIERS) - 1))
    dlg_n, act_n, obj_n, near_n, place_n = _TIERS[idx]
    lvl = max(0, int(squeeze))  # only positive levels trim durable-view caps
    p = state.get("player") or {}
    # Transient-zero guard: the engine occasionally reports hp:0 for a frame
    # (e.g. right after a save loads or during a schedule transition) even when
    # the avatar is alive and full. A lone hp:0 with dead:false made the model
    # panic and hunt a healer. If hp reads 0 but we're NOT dead, treat it as the
    # last-known-good hp (or max_hp) so the model isn't misled by a glitch.
    _hpz = p.get("hp")
    if _hpz == 0 and not p.get("dead"):
        _lastgood = summarize_state._last_good_hp if hasattr(summarize_state, "_last_good_hp") else None
        p = dict(p)
        p["hp"] = _lastgood if _lastgood else (p.get("max_hp") or 1)
    elif isinstance(_hpz, int) and _hpz > 0:
        summarize_state._last_good_hp = _hpz
    nearby = state.get("nearby") or []
    objects = state.get("objects") or []
    # Only surface dialog fields when a conversation is actually open, so the
    # model isn't misled by stale npc_text into pressing space forever.
    in_convo = bool(state.get("conversation_in_progress"))
    view = {
        "turn": state.get("turn"),
        # Near the top: your own hunger was a bare number among your stats and
        # a companion's a word in the party list, and both were overlooked.
        "hungry": _who_is_hungry(state),
        "standing_by": state.get("standing_by") or None,
        "under_sail": (f"your ship is at ({state['ship']['tx']},{state['ship']['ty']}); "
                       '"sail" steers it' if state.get("ship") else None),
        "wounded": _who_is_wounded(state),
        "poisoned": _who_is_poisoned(state),
        "enemies": state.get("enemies") or None,
        "hazards": _tell_hazards(state),
        "fight": state.get("fight") or None,
        "music_changed": state.get("music_changed") or None,
        "health_changed": state.get("health_changed") or None,
        "teleported": state.get("teleported") or None,
        "player": {
            "tx": p.get("tx"), "ty": p.get("ty"), "tz": p.get("tz", 0),
            "hp": p.get("hp"), "max_hp": p.get("max_hp"),
            "hp_pct": (round(100 * p.get("hp", 0) / p["max_hp"])
                       if p.get("max_hp") else None),
            "gold": p.get("gold"),
            "food": p.get("food"),
            "dead": p.get("dead"),
            **({"conditions": p.get("conditions")} if p.get("conditions") else {}),
            **({"standing_on": state.get("ground")} if state.get("ground") else {}),
            **({"land_around": ", ".join(
                    k for k, _ in sorted((state.get("terrain_seen") or {}).items(),
                                         key=lambda kv: -kv[1])[:6])}
               if state.get("terrain_seen") and not state.get("indoors") else {}),
            # ALWAYS-ON inventory so the agent knows what it holds without
            # spending a turn on the 'inventory' tool (a human always sees this).
            "worn": p.get("worn") or {},
            "carrying": _tally(p.get("carrying") or []),
            **({"fights_with": _weapon(p["fights_with"])} if p.get("fights_with") else {}),
            **({"other_weapons": _spare_weapons(p)} if _spare_weapons(p) else {}),
            **({"your_combat_mode": state["fights"]} if state.get("fights") not in (None, "", "nearest") else {}),
            **({"mana": p.get("mana"), "spells": _spell_list(p["spells"])} if p.get("spells") else {}),
            **({"stats": dict(p["stats"], note=(
                "training_points are what a trainer spends (with his fee) to raise "
                "a skill" + _tip(": none left means training would be wasted gold")))}
               if p.get("stats") else {}),
        },
        "time_of_day": state.get("time_of_day"),
        "hour": state.get("hour"),
        "is_night": state.get("is_night"),
        "in_combat": state.get("in_combat"),
        # Synthesized "sense of place" from nearby object clusters (a human sees
        # hay+stalls+horse and knows it's a stable; the flat object list doesn't
        # convey that). Only when NOT mid-conversation, to avoid clutter.
        **({"you_appear_to_be_in": _recognize_place(objects, nearby, state)}
           if (not in_convo and _recognize_place(objects, nearby, state)) else {}),
        # Zork-style narrated room description (LLMs read prose far better than a
        # coordinate table): where you are + people + actionable objects and
        # their state. Grounded in real fields; scenery de-prioritized.
        **({"room_description": (describe_room(state, _recognize_place(objects, nearby, state))
                                 + " " + _ways_out(state, kb)).strip()}
           if not in_convo else {}),
        "conversation_in_progress": in_convo,
        "conversation_active": state.get("conversation_active"),
        "npc_text": ((state.get("_speech_so_far") or state.get("npc_text"))
                     if in_convo else None),
        # SYNTHETIC CONTINUE: the model handles "pick an option from a list" well
        # but doesn't reliably reach for the separate `continue` action when an
        # NPC is mid-speech (no real choices). So when we're in a conversation
        # with no answer choices yet, present a single synthetic option
        # "(continue)" - selecting it (answer index 0) is translated to the real
        # `continue` action in the dispatch. Meets the model where it's competent.
        "answers": (
            (state.get("answers") or [])
            if (in_convo and (state.get("answers")))
            else (["(continue - the speaker has more to say; select this to hear it)"]
                  if (in_convo and not state.get("number_prompt")) else [])
        ),
        **({"number_question": (
                "The game is asking you for a NUMBER between "
                f"{state.get('number_min', 0)} and {state.get('number_max', 0)}"
                + (f" (in steps of {state.get('number_step')})"
                   if (state.get("number_step") or 1) > 1 else "")
                + '. Reply with {"type":"set_number","value":N}.'
                + _tip(" If the speaker "
                "asked a question, N is your ANSWER to it - work it out from "
                "what you know or carry (e.g. a map); a wrong number counts."))}
           if state.get("number_prompt") else {}),
        **({"parting_words": state["_parting_words"]}
           if state.get("_parting_words") else {}),
        **({"map_open": "You are holding your map open in front of you"
                        + (" (picture attached)." if state.get("_map_pictured")
                           else " - but you cannot see pictures, so you cannot "
                                "read it.")
                        + " It is put away when you do anything else."}
           if state.get("map_open") else {}),
        "ambient_speech": state.get("ambient_speech") or [],
        "nearby": [
            {"name": n.get("name"),
             # ABSOLUTE tile (same frame as your position and goto targets), plus
             # a short compass hint. Use tx,ty directly with goto.
             "tx": (n.get("tx") if n.get("tx") is not None
                    else (p.get("tx", 0) + n.get("dx", 0))),
             "ty": (n.get("ty") if n.get("ty") is not None
                    else (p.get("ty", 0) + n.get("dy", 0))),
             "tz": (p.get("tz", 0) or 0) + (n.get("dz", 0) or 0),
             **_other_floor((p.get("tz", 0) or 0) + (n.get("dz", 0) or 0), p.get("tz", 0)),
             "dir": _compass(n.get("dx", 0), n.get("dy", 0)),
             "status": ("talked" if kb and n.get("name")
                        and kb.talk_status(n["name"]) != "new" else "new"),
             **({"fierce_kind": "attacking nobody"} if _only_fierce(n)
                else {"HOSTILE": True} if n.get("hostile") else {}),
             **({"condition": n["condition"]} if n.get("condition") else {})}
            for n in nearby[:near_n] if not n.get("in_party")
        ],
        # Party companions are shown separately - they follow you and have no
        # new information, so do NOT "talk" to them to investigate.
        "party": ([
            (m.get("name") or "?")
            + f" (hp {m.get('hp')}/{m.get('max_hp')}"
            + (", POISONED" if m.get("poisoned") else "")
            + ((f", food {m.get('food')}" if isinstance(m.get("food"), int)
                and not _ADVICE else ""))
            + (f", {_hunger_word(m.get('food'))}"
               + _tip(" - feed them: 'use' a food item with \"on\": their name")
               if _hunger_word(m.get("food")) else "")
            + (", asleep" if m.get("asleep") else "")
            + (", under protection" if m.get("protected") else "")
            + (", DEAD" if m.get("dead") else "")
            + (f", {m.get('mode')}" if m.get("mode") and m.get("mode") != "following you" else "")
            + (f", {_weapon(m['fights_with'])}" if m.get("fights_with") else "")
            + (f", also carries: {'; '.join(_spare_weapons(m))}" if _spare_weapons(m) else "")
            + (f", wears: {_wears(state, m.get('name'))}" if _wears(state, m.get("name")) else "")
            + (f", fights: {m['fights']}" if m.get("fights") not in (None, "", "nearest") else "")
            + (", with you" if max(abs(m.get("dx", 0)), abs(m.get("dy", 0))) <= 12
               else f", NOT with you: {_compass(m.get('dx', 0), m.get('dy', 0))} tiles away")
            + ")"
            for m in state.get("party_members")]
            if state.get("party_members") is not None
            else [n.get("name") for n in nearby if n.get("in_party") and n.get("name")]),
        "objects": [
            {"name": o.get("name"),
             "tx": p.get("tx", 0) + o.get("dx", 0),
             "ty": p.get("ty", 0) + o.get("dy", 0),
             "tz": (p.get("tz", 0) or 0) + (o.get("dz", 0) or 0),
             **_other_floor((p.get("tz", 0) or 0) + (o.get("dz", 0) or 0), p.get("tz", 0)),
             "dir": _compass(o.get("dx", 0), o.get("dy", 0)),
             **({"body": True} if o.get("body") else {}),
             **({"searchable_container": True} if o.get("container") else {}),
             **({"contents": o.get("contents")} if o.get("contents") else {}),
             **({"corpse_not_lootable": True} if o.get("corpse") else {}),
             **({"owned": True} if o.get("owned") else {}),
             **({"town_exit": True} if o.get("town_exit") else {})}
            for o in objects[:obj_n]
        ],
        # NOTE: the ASCII "grid"/"grid_legend" are intentionally NOT sent to
        # the model. LLMs read a top-down ASCII map poorly, and it duplicated
        # the (much better) prose room_description + the structured objects/
        # nearby lists - three representations of the same space bloated the
        # prompt and added confusion. The raw state["grid"] is still used by the
        # wedge-escape logic and the inspector map; we just don't burden the
        # model's prompt with it.
    }
    # ELEVATION: only surface it when it actually matters (tz != 0). On normal
    # ground turns we say NOTHING about elevation/walls/descending - even a "you
    # are at ground" note keeps the concept salient and primes the model to
    # hallucinate being "on a wall". Teach it live, only when it is true.
    _tz = (p.get("tz", 0) or 0)
    if abs(_tz) >= _STOREY:
        view["player"]["elevation"] = _tz
        view["player"]["level"] = (
            f"up high (elevation {_tz})"
            + _tip("; to come down, goto a ground tile or known place")
            if _tz >= _STOREY else
            f"underground (elevation {_tz})" + _tip("; go up to reach the surface"))

    # Advisory: how many recent turns pursued the SAME goal. Surfacing this lets
    # the model NOTICE a cycle and change tack on its own (no steering).
    _streak = state.get("same_goal_streak")
    if _ADVICE and _streak and _streak >= 3:
        view["same_goal_streak"] = _streak
        # ESCALATING FRUSTRATION (first-person, unmissable) - a human player who
        # repeats the same thing with no result gets frustrated and CHANGES what
        # they're doing. Model the same felt sense, escalating with the streak,
        # and always offer concrete DIFFERENT actions so "stop" isn't a dead end.
        _last_reason = ""
        _rh = []    # (was `session.get(...)`: no session here - every turn
                    # raised NameError once the no-progress streak got long)
        if _rh:
            _last_reason = _rh[-1]
        if _streak >= 6:
            view["I_AM_STUCK_IN_A_LOOP"] = (
                f"STOP. I have tried \"{_last_reason}\" about {_streak} times in a "
                "row and NOTHING has changed. This approach DOES NOT WORK - "
                "repeating it again is pointless. A real adventurer would give up "
                "on this and do something COMPLETELY different. This turn I MUST "
                "pick a different KIND of action - NOT another goto/look at the "
                "same thing. Concretely, do ONE of: (a) if I'm next to it, "
                "actually INTERACT - open / take / loot / talk / use - instead of "
                "just moving toward it; (b) walk AWAY to somewhere I have not been "
                "(explore an unvisited direction, or goto a different known "
                "place); (c) talk to a NEW person for a fresh lead; (d) accept "
                "this sub-task may be DONE or a dead end, and pursue a different "
                "quest/lead. Choose one now.")
        else:
            view["progress_note"] = (
                f"I have pursued \"{_last_reason}\" ~{_streak} turns running with no "
                "result. If it isn't working, STOP repeating it: if I'm already "
                "next to my target, INTERACT with it (open/take/talk/use) rather "
                "than moving toward it again; otherwise question the goal (is it "
                "real? is it already done?) and try a different lead.")
        # If the stall is navigational, point at the always-on 'navigation'
        # block: goto a known place BY NAME rather than walking toward stairs/
        # walls. (The full landmark list with bearings is always in context.)
        view["navigation_reminder"] = (
            "If you are stuck trying to REACH somewhere: see the 'navigation' "
            "block for known places with bearings/distances and goto one BY "
            "NAME. Do NOT climb stairs/walls to reach a building - walk to it on "
            "the ground. If your target is not a known place yet, EXPLORE a "
            "direction you have not been (blank areas on the map).")
    if state.get("last_move_failed"):
        view["MOVE_FAILED"] = (
            "Your LAST move did NOT change your position."
            + _tip(" It was BLOCKED (a wall, "
            "water, a barrier, or stairs from the wrong side). Do not just repeat "
            "the same move. Try a DIFFERENT direction, go around, or pick another "
            "route/target."))
    _tsp = state.get("turns_since_progress") or 0
    if _ADVICE and _tsp >= 15:
        view["NO_PROGRESS_WARNING"] = (
            f"You have made NO real progress (no quest resolved, no new person "
            f"met) for {_tsp} turns. Whatever you are doing is NOT working. STOP "
            "and change strategy completely: go somewhere you have NOT been, talk "
            "to someone NEW, or pick a different quest. Do not keep repeating the "
            "same attempt. ALSO RE-CHECK YOUR ASSUMPTIONS: if you are blocked "
            "waiting on a prerequisite, VERIFY you actually have it - review your "
            "FINISHED quests (quests finished:true). A quest you marked DONE may "
            "NOT truly be complete (e.g. you closed 'get the password' but never "
            "actually received it) - if so, that goal is still OPEN; go finish it "
            "for real. Also re-read your NPC notes: the person who blocks you "
            "usually TOLD you exactly what you still need and WHO gives it.")
    if _ADVICE and state.get("stuck_in_place"):
        view["STUCK_WARNING"] = (
            "You have NOT MOVED for ~10 turns - you are re-trying variations of "
            "the same thing in one spot. This is a dead end. Do something "
            "DIFFERENT now: walk AWAY to a new area (goto a distant known place "
            "or explore), or talk to a NEW person. Whatever you keep trying here "
            "is NOT working - abandon it.")
    if _ADVICE and (p.get("tz", 0) or 0) >= _STOREY:   # tz 1-4 is straw, a step, a rug
        view["ELEVATION_NOTE"] = (
            f"You are UP on an elevated surface (a wall walkway / upper floor, "
            f"elevation {p.get('tz')}). Most people and items are at GROUND level "
            "and are NOT reachable from up here. If you're looking for someone, "
            "come back DOWN (walk back to the stairs/ramp and descend) unless you "
            "specifically need something up here.")
    elif _ADVICE and (p.get("tz", 0) or 0) <= -1:
        view["ELEVATION_NOTE"] = (
            f"You are UNDERGROUND (elevation {p.get('tz')}, in a cave/cellar/"
            "dungeon). To return to the surface, find stairs/a ladder and go UP.")
    # Correct a STALE plot summary: if the agent's own summary says it's on the
    # wall / elevated / needs to descend, but it is ACTUALLY at ground (tz 0),
    # flag the contradiction so it rewrites its summary and stops "finding stairs
    # down". (It authored a true fact earlier and never updated it once it came
    # down - a false belief that keeps it hunting a non-existent descent.)
    if _ADVICE and kb is not None and (p.get("tz", 0) or 0) == 0:
        _sl = (kb.episodic_summary or "").lower()
        if any(w in _sl for w in ("on the wall", "on fortress wall", "on the fortress wall",
                                  "on fortress roof", "on the roof", "fortress roof",
                                  "on the wall", "rooftop", "upper floor",
                                  "elev 1", "elev 2", "elev 3", "elev 4", "elev 5",
                                  "elevated", "descend to ground", "must descend",
                                  "find stairs down", "stairs down", "stairs down are",
                                  "descend to the ground", "get down", "climb down")):
            view["ELEVATION_CORRECTION"] = (
                "IMPORTANT: your plot summary says you are UP HIGH (on a wall/"
                "roof/upper floor) and need to DESCEND - but you are ALREADY at "
                "GROUND LEVEL (tz 0) now. That part of your summary is STALE and "
                "is making you waste turns 'descending'. REWRITE your plot_summary "
                "to remove any 'on the roof/wall / must descend / stairs down' "
                "text, and pursue your goal at ground level directly.")
    doors = state.get("doors") or []
    if doors:
        view["doors"] = [
            {"name": d.get("name"), "tx": p.get("tx", 0) + (d.get("dx") or 0),
             "ty": p.get("ty", 0) + (d.get("dy") or 0),
             "dir": _compass(d.get("dx") or 0, d.get("dy") or 0),
             "closed": d.get("closed"), **({"lock": d["lock"]} if d.get("lock") else {})}
            for d in doors[:6]
        ]
    if kb is not None:
        # The quest being worked on in full, the others in a line each: what is
        # next, where and with whom is what decides a turn. "quests" shows all.
        view["quests"] = kb.quests_for_prompt()
        if not in_convo:
            view["people_met"] = kb.people_by_town()
        if kb.episodic_summary:
            view["story_so_far"] = kb.episodic_summary
        _due = kb.summary_due()
        if _due:            # upkeep of its own memory, not advice on playing
            view["story_so_far_update_due"] = _due
        # People/places NPCs told you to go to that you haven't yet.
        _leads = kb.open_leads(5)
        if _leads and _ADVICE:
            view["leads_to_follow"] = _leads
        # Operator/viewer HINTS, but AGE-BOUNDED so chat guidance scrolls out
        # with the turn-memory window instead of accumulating forever. Anything
        # important enough to keep became a QUEST (persists in the quest log).
        _hint_age = state.get("_turn_window_override") or 300
        rh = kb.recent_hints_within(_hint_age, kb.turn_counter, limit=5)
        if not _ADVICE:     # the driver's own "where you left off" is not a hint
            rh = [h for h in rh if not str(h).startswith("RESUMING - ")]
        if rh:
            view["operator_hints"] = rh
        if not in_convo:
            places = kb.places_for_prompt(p.get("tx", 0), p.get("ty", 0), limit=place_n)
            if places:
                view["places"] = places
        topics = kb.topics_view(8 if lvl >= 2 else 14)
        if topics:
            view["topics"] = topics
        # Spots already searched and empty - stated IMPERATIVELY so the agent
        # stops returning to the same looted body/container/bag.
        se = kb.searched_empty_view(10)
        if se:
            view["already_searched_empty_DO_NOT_RETURN" if _ADVICE
                 else "already_searched_empty"] = se
        if se and _ADVICE:
            view["already_searched_note"] = (
                f"You have already opened {len(se)} spot(s) and found them EMPTY "
                "(listed above). Searching or gotoing them again wastes turns - the "
                "item is NOT there. Pursue a DIFFERENT lead.")
        # If we're in a conversation, proactively show what we've already asked
        # THIS person and what we have NOT asked yet, so the agent doesn't
        # re-ask covered topics or forget an important one (e.g. "key").
        _cnpc = state.get("_convo_npc")
        if (in_convo and _cnpc and _cnpc not in ("?", "unknown speaker")
                and not state.get("number_prompt")):
            _rec = kb.recall_npc(_cnpc)
            if _rec.get("known"):
                _asked_l = {str(t).lower() for t in (_rec.get("topics_asked") or [])}
                _un = [t for t in (_rec.get("topics_unasked") or [])
                       if str(t).lower() not in _asked_l
                       and str(t).lower() != "bye" and not kb._is_reply(t)]
                _pn = (kb.npcs.get(_cnpc) or {}).get("notes")
                if _pn:
                    view["my_notes_on_them"] = _pn[-6:]
                if _un:
                    view["not_yet_asked_this_npc"] = _un
        if not in_convo:
            _here = [kb.person_view(n["name"]) for n in nearby[:near_n]
                     if n.get("name") and not n.get("in_party")
                     and (kb.npcs.get(n["name"]) or {}).get("times_talked")
                     and n["name"] != n["name"].lower()]
            if _here:
                view["people_here"] = _here
        # Growing window of recent CONVERSATION (story/clues live here) and a
        # short window of recent ACTIONS (to avoid repeating yourself). These
        # shrink under context pressure; what scrolls off is folded into
        # story_so_far by the driver's budget loop, so clues are not lost.
        dh = kb.dialogue_view(dlg_n if in_convo else 8)
        if dh:
            view["recent_dialogue"] = dh
        # The last things done. It was 450 lines, half of the whole prompt, and
        # nobody read past the last few; what matters for longer belongs in the
        # quests and notes, and everything said is in recall.
        _ov = state.get("_turn_window_override")
        ah = kb.action_view(_ov or (12 if in_convo else 30 if lvl < 2 else 15))
        # NOTE: action_log is intentionally added LAST (just before return) so it
        # is the final thing in the context - it is the continuously-appended
        # temporal memory and belongs at the bottom for readability + recency.
        # ALWAYS-ON navigation summary: structured, text-first list of known
        # landmarks with tile, compass bearing, and distance from you, nearest
        # first. LLMs reason over this far better than an ASCII map, and having
        # it always present means the agent does NOT need to call the map tool
        # just to orient. goto any of these BY NAME.
        try:
            _pp_nav = state.get("player") or {}
            _nav = kb.navigation_summary(_pp_nav.get("tx", 0), _pp_nav.get("ty", 0))
            if _nav:
                # PROACTIVE arrival hint: name any known landmark(s) the agent is
                # already ON/next to (dist <= 2), so it sees "you're already here"
                # BEFORE deciding - and stops re-issuing goto to a place it's
                # standing in (the #1 wasted-turn loop). General: works for any
                # landmark in any quest.
                _hx, _hy = _pp_nav.get("tx", 0), _pp_nav.get("ty", 0)
                _at_now = [n["name"] for n in _nav
                           if n.get("name") and n.get("tile")
                           and max(abs(n["tile"][0] - _hx), abs(n["tile"][1] - _hy))
                               <= _ARRIVAL_RADIUS]
                nav = {
                    "you_are_at": [_pp_nav.get("tx", 0), _pp_nav.get("ty", 0)],
                    "known_places_nearest_first": _nav,
                    **({} if not _ADVICE else {"how_to_use": ("goto any place BY NAME (e.g. {\"type\":\"goto\","
                                   "\"name\":\"stables\"}) - it pathfinds there. "
                                   "A building is reached on the GROUND, not by "
                                   "climbing stairs. Use the 'map' tool only for a "
                                   "visual overview of explored vs unexplored areas.")}),
                }
                # Also "at" a known place when what you can see and walk to
                # says you're in it (e.g. inside the stables, 9 tiles from the
                # one tile remembered for it).
                _seen_in = _recognize_place(state.get("objects") or [],
                                            state.get("nearby") or [], state).lower()
                _inside = {_building_youre_in(state, kb).lower()} - {""}
                _at_now += [n["name"] for n in _nav
                            if n.get("name") and n["name"] not in _at_now
                            and ((_seen_in and n["name"].lower() in _seen_in)
                                 or n["name"].lower() in _inside)]
                if _at_now:
                    nav["you_are_ALREADY_AT" if _ADVICE else "you_are_in_or_at"] = _at_now
                if _at_now and _ADVICE:
                    nav["arrival_directive"] = (
                        f"You are ALREADY standing at: {', '.join(_at_now)}. Do "
                        f"NOT 'goto' {'/'.join(_at_now)} again - you are here. "
                        "Either INVESTIGATE right here (open a container/body and "
                        "take items, talk to someone, read a sign, go through a "
                        "door), or if you've already done that, treat this place "
                        "as DONE and 'goto' a DIFFERENT place by name.")
                if _ADVICE:
                    view["navigation"] = nav
                elif not in_convo:
                    _town = kb.town_at(_pp_nav.get("tx", 0), _pp_nav.get("ty", 0))
                    _in_at = ([_town] if _town else []) + [a for a in _at_now if a != _town]
                    if _in_at:
                        view["you_are_in_or_at"] = _in_at
            _bv = kb.buildings_view(_pp_nav.get("tx", 0), _pp_nav.get("ty", 0), 8)
            if _bv and not in_convo:
                view["buildings_nearby"] = _bv
        except Exception:
            pass
        # PROACTIVE hunger warning (informational only - the agent decides). When
        # food is getting low, make it impossible to miss so the LLM eats BEFORE
        # it starves. We do NOT name which item or auto-eat: identifying what in
        # the pack is edible (apple, mutton, bread, cheese...) and choosing to
        # 'use' it is the agent's own reasoning - a general mechanic (carried
        # consumables must be actively used), not a scripted rescue.
        # Arriving somewhere with people and houses you have not looked at is
        # an event a player notices ("a village!"); the agent's road-following
        # walked it straight through Paws. Say so, generically.
        if _ADVICE and kb is not None and not in_convo:
            _animals = ("fox", "cow", "sheep", "snake", "fish", "dog", "cat", "horse",
                        "chicken", "bird", "rat", "deer", "rabbit", "bee", "insect",
                        "gull", "parrot", "wolf", "bear", "spider", "slime", "bat")
            _px, _py = p.get("tx", 0), p.get("ty", 0)
            _unmet = sorted({n.get("name") for n in state.get("nearby") or []
                             if n.get("name") and not n.get("hostile")
                             and not n.get("in_party")
                             and not any(a in n["name"].lower() for a in _animals)
                             and (kb.npcs.get(n["name"]) or {}).get("times_talked", 0) == 0})
            _unent = [r for r in getattr(kb, "buildings", {}).values()
                      if not r.get("visited") and not kb.is_not_a_building(r)
                      and max(abs((r["x0"] + r["x1"]) // 2 - _px),
                              abs((r["y0"] + r["y1"]) // 2 - _py)) <= 70]
            if _unmet and len(_unent) >= 2:
                view["UNEXPLORED_SETTLEMENT"] = (
                    f"There are people here you have not spoken to ({', '.join(_unmet[:5])}) "
                    f"and {len(_unent)} buildings you have not entered. Every town and "
                    "village holds its own clues, quests, supplies and help - look "
                    "around and talk to people before travelling on.")
        _foes = [n for n in state.get("nearby") or []
                 if n.get("hostile") and max(abs(n.get("dx", 99)), abs(n.get("dy", 99))) <= 14]
        if _ADVICE and _foes and not in_convo:
            _fn = sorted({f.get("name") or "creature" for f in _foes})
            view["DANGER"] = (
                "HOSTILE nearby: " + ", ".join(_fn) + ". It will attack you (some "
                "strike or spit from a distance and can poison). Decide NOW: "
                '"attack" it (your companions join in), or get well away - do not '
                "just carry on with what you were doing."
                + ("" if state.get("in_combat") else " You are not in combat mode."))
        _conds = (state.get("player") or {}).get("conditions") or []
        if _ADVICE and "poisoned" in _conds:
            view["POISON_WARNING"] = (
                "You are POISONED (you glow green): you keep losing health until "
                "it is cured or wears off. A healer cures poison; so do some "
                "potions and spells. Do not stay in whatever poisoned you.")
        try:
            _fd = (state.get("player") or {}).get("food")
            if _ADVICE and isinstance(_fd, int) and _fd <= 10:
                _sev = "CRITICALLY LOW - you will START STARVING soon" if _fd <= 4 \
                       else "getting LOW"
                view["HUNGER_WARNING"] = (
                    f"Your food is {_sev} (food={_fd}). EAT NOW: look at your "
                    "'carrying' list, pick an item that is edible (e.g. bread, "
                    "apple, mutton, cheese, meat, fish), and 'use' it "
                    "(e.g. {\"type\":\"use\",\"name\":\"apple\"}) - that eats it "
                    "and restores food. Do this before you starve.")
        except Exception:
            pass
        # ALWAYS-ON activity scorecard: shows lifetime counts of physical
        # investigation (searched / picked up / opened / read) vs talking, so a
        # stateless model can NOTICE if it has been talking without ever
        # searching the world for clues or items. This is fair self-knowledge a
        # human player has, and it does NOT reveal any puzzle solution.
        try:
            if _ADVICE:
                view["what_i_have_actually_done"] = kb.activity_scorecard()
            # ESCALATING NUDGE: if you've talked a lot but NEVER searched or
            # picked anything up, you are stuck in conversation-only mode. Many
            # quests need a PHYSICAL clue/item you must FIND. Push hard toward
            # exploring buildings and searching containers.
            _sc = kb.activity_scorecard()
            _talked = _sc.get("talked to people", 0)
            _opened = _sc.get("containers/bodies opened", 0)
            _took = _sc.get("items picked up / taken", 0)
            if _ADVICE and _talked >= 8 and (_opened + _took) == 0:
                view["INVESTIGATE_NOW"] = (
                    f"You have TALKED {_talked} times but OPENED 0 containers/"
                    "bodies and TAKEN 0 items. Talking alone will NOT solve this "
                    "- the clue/item you need is a PHYSICAL thing to find. STOP asking "
                    "questions: ENTER a building, walk RIGHT UP to a chest/desk/"
                    "barrel (adjacent, ~1 tile), and 'open' it, then 'take' items. If a door is "
                    "locked, 'unlock' it. Do this for SEVERAL turns, trying "
                    "DIFFERENT buildings you haven't entered.")
        except Exception:
            pass
        # CONVERSATION FOCUS: tag each answer option as already-explored vs open,
        # so the agent pursues OPEN topics and avoids re-picking a branch it has
        # fully explored (the churn where it re-asks the same topics). It MAY
        # still revisit an asked topic if it believes quest progress unlocked
        # something new - but by default, skip the [asked] ones.
        if in_convo:
            _ans = state.get("answers") or []
            if _ans:
                # Who we are talking to; only if unknown, the nearest person (in a
                # tavern that was somebody else, and nothing showed as asked).
                _cnpc = state.get("_convo_npc")
                if _cnpc == "?":
                    _cnpc = None
                _best = 1e9
                for _n in (nearby if not _cnpc else []):
                    if _n.get("in_party") or not _n.get("name"):
                        continue
                    _d = abs(_n.get("dx", 0)) + abs(_n.get("dy", 0))
                    if _d < _best:
                        _best, _cnpc = _d, _n.get("name")
                _asked = set()
                if _cnpc and kb:
                    _asked = {str(a).strip().lower()
                              for a in (kb.recall_npc(_cnpc) or {}).get("topics_asked", [])}
                _tagged = []
                _open_left = 0
                for _i, _a in enumerate(_ans):
                    _is_asked = str(_a).strip().lower() in _asked
                    if not _is_asked:
                        _open_left += 1
                    _tagged.append(f"{_i}: {_a}" + ((_tip("  [asked - branch explored]") or "  [asked]") if _is_asked else ""))
                view["conversation_options"] = _tagged
                if _ADVICE:
                  view["CONVERSATION_TIP"] = (
                    "Pick an OPEN option (not marked [asked]). Options marked "
                    "[asked] are branches you already fully explored - do NOT "
                    "re-pick them unless you think a quest you advanced unlocked "
                    "new dialogue there. "
                    + ("No open topics remain - say goodbye/leave and move on."
                       if _open_left == 0 else
                       f"{_open_left} open topic(s) remain."))
    if last_look:
        view["look_description"] = last_look
    if alert:
        view["alert"] = alert
    _pb = getattr(kb, "passed_by", None) if kb is not None else None
    if _pb and _pb[1] and kb.turn_counter - _pb[0] <= 1:
        view["passed_on_your_walk"] = _pb[1]
    if kb is not None and state.get("sights"):
        _si = _sights(state, kb)
        _remember_sights(_si, kb)
        if _si:
            _pp = state.get("player") or {}
            view["striking_sights"] = [_sight_line(s, _pp.get("tx", 0), _pp.get("ty", 0)) for s in _si[:10]]
    if state.get("recalled") is not None:
        # The full saved dialogue tree the agent asked to recall this turn.
        view["recalled"] = state["recalled"]
    if state.get("quest_detail") is not None:
        # Full quest log the agent asked to review this turn (notes/prereqs).
        view["quest_detail"] = state["quest_detail"]
    if state.get("area_map") is not None:
        # Town-scale explored-area overview the agent requested via the map tool.
        view["area_map"] = state["area_map"]
    if state.get("examined") is not None:
        # Close look at one thing the agent asked to examine.
        view["examined"] = state["examined"]
    if state.get("local_map") is not None:
        # Local z-slice grid the agent requested via the local_map tool.
        view["local_map"] = state["local_map"]
    # ACTION LOG LAST: the continuously-appended temporal memory goes at the very
    # BOTTOM of the context so the newest turns are the final thing the model
    # reads (best for recency/attention) and nothing static sits below it.
    try:
        if ah:
            view["action_log"] = ah
    except NameError:
        pass
    if in_convo:        # nothing to walk to or pick up while someone talks
        for k in ("objects", "doors", "nearby", "already_searched_empty",
                  "you_appear_to_be_in", "look_description", "room_description"):
            view.pop(k, None)
    return _render_view(view)


def _hunger_word(food) -> str:
    """The game's own three stages: at 9 a character says he is hungry, at 4
    that he needs food, at 0 that he is starving (and loses health)."""
    if not isinstance(food, int) or food > 9:
        return ""
    return "STARVING" if food <= 0 else "VERY HUNGRY" if food <= 4 else "HUNGRY"


def _companion_speaking(state, partner):
    """The companion who speaks up in a talk with somebody else, or None: the
    game shows their face beside the other's."""
    who = state.get("speaker")
    if not who or who == partner or partner in (None, "", "?", "unknown speaker"):
        return None
    return who if any(m.get("name") == who for m in state.get("party_members") or []) else None


def _weapon(w) -> str:
    """What somebody fights with, in a few words: "bow (ranged 10; 12 arrows)"."""
    if not isinstance(w, dict):
        return ""
    shots = w.get("shots")
    what = []
    if w.get("damage") is not None:
        what.append(f", damage 1-{w['damage']}")
        if w.get("two_hands"):
            what.append(", two hands")
        if w.get("does"):
            what.append(f", {w['does']}")
    return (f"{w.get('name')} ({w.get('kind')}, reach {w.get('range')}{''.join(what)}"
            + ("" if shots is None else "; " + (", ".join(f"{n} {k}" for k, n in shots.items())
                                                or "NOTHING TO SHOOT: out of ammunition")
                                    + ("; RUNNING OUT" if 0 < sum(shots.values()) <= 6
                                       and w.get("kind") == "ranged" else "")) + ")")


def _wears(state: dict, name) -> str:
    """What a companion has on, their weapon and pack aside."""
    sh = next((h for h in state.get("sheets") or [] if h.get("name") == name), {})
    return ", ".join(str(v) for k, v in (sh.get("worn") or {}).items()
                     if k not in ("weapon", "quiver", "backpack"))


def _door_state(d: dict) -> str:
    if not d.get("closed"):
        return "open"
    return {"magic": "closed by a MAGIC lock (a green sign glows on it)",
            "locked": "LOCKED"}.get(d.get("lock"), "closed")


def _spare_weapons(who: dict) -> list:
    """The weapons somebody carries besides the one they fight with."""
    held = (who.get("fights_with") or {}).get("name")
    return [_weapon(w) for w in who.get("weapons") or [] if w.get("name") != held]


def _spell_list(spells: list) -> list:
    """The spells in the book, one line each: what it takes, and why not now."""
    return [f"{s['name']} ({s['mana']} mana"
            + (f", {s['reagents']}: enough for {s.get('enough_for')}"
               if s.get("reagents") and s.get("enough_for", -1) > 0
               else f", {s['reagents']}" if s.get("reagents") else "") + ")"
            + (" - aimed" if s.get("aimed") else "")
            + (f" - CAN'T NOW: {s['cannot']}" if s.get("cannot") else "")
            for s in spells]


def _who_is_wounded(state: dict) -> str:
    """Everyone in the party below full health, yourself too; worst first."""
    p = state.get("player") or {}
    who = [("YOU", p)] + [(m.get("name") or "?", m)
                          for m in state.get("party_members") or [] if not m.get("dead")]
    hurt = [(m["hp"] / m["max_hp"], n, m) for n, m in who
            if isinstance(m.get("hp"), int) and m.get("max_hp") and m["hp"] < m["max_hp"]]
    return ", ".join(f"{n} {m['hp']}/{m['max_hp']}"
                     + (" UNCONSCIOUS" if m["hp"] <= 0 else " BADLY" if f <= 0.34 else "")
                     for f, n, m in sorted(hurt, key=lambda h: h[:2])) or None


def _who_is_poisoned(state: dict) -> str:
    """Everyone in the party, yourself too, who loses health to poison."""
    who = (["YOU"] if "poisoned" in ((state.get("player") or {}).get("conditions") or [])
           else []) + [m.get("name") or "?" for m in state.get("party_members") or []
                       if m.get("poisoned") and not m.get("dead")]
    return (", ".join(who) + " - losing health until it is cured or wears off"
            if who else None)


def _trouble(state: dict) -> dict:
    """What a player breaks off a walk for, by a name for each: somebody newly
    poisoned, near death or left behind."""
    out = {}
    if "poisoned" in ((state.get("player") or {}).get("conditions") or []):
        out["poison"] = "you are POISONED"
    for m in state.get("party_members") or []:
        n = m.get("name") or "?"
        if m.get("dead"):
            continue
        if m.get("poisoned"):
            out.setdefault("poison", f"{n} is POISONED")
        if (m.get("hp") or 0) * 3 <= (m.get("max_hp") or 0):
            out["hurt " + n] = f"{n} is badly hurt, {m.get('hp')} of {m.get('max_hp')} health"
        if max(abs(m.get("dx") or 0), abs(m.get("dy") or 0)) > 30:
            out["lost " + n] = (f"{n} has been left behind, "
                                f"{_compass(m.get('dx') or 0, m.get('dy') or 0)} tiles away")
    return out


def _wait_for_stragglers(exult, trouble: dict, told: dict) -> bool:
    """Somebody fell behind on a walk: stand still till they catch up, as a
    player does. False if they don't, or if there is other trouble."""
    if any(k not in told and not k.startswith("lost ") for k in trouble):
        return False
    exult.act({"type": "stop"})
    for i in range(48):
        time.sleep(0.25)
        if i % 8 == 1:
            exult.act({"type": "wait"})     # calls them
        st = exult.observe()
        if st.get("held") or st.get("conversation_in_progress") or any(
                k not in told and not k.startswith("lost ") for k in _trouble(st)):
            return False
        if all(max(abs(m.get("dx") or 0), abs(m.get("dy") or 0)) <= 12
               for m in st.get("party_members") or [] if not m.get("dead")):
            return True
    return not any(k not in told for k in _trouble(exult.observe()))


def _tally(names: list) -> list:
    """The same things counted together, in the order found: "torch x2"."""
    n = {}
    for name in names:
        n[name] = n.get(name, 0) + 1
    return [f"{k} x{c}" if c > 1 else k for k, c in n.items()]


def _who_is_hungry(state: dict) -> str:
    """Everyone in the party, yourself too, who needs to eat; worst first."""
    p = state.get("player") or {}
    who = [("YOU", p.get("food"))] + [
        (m.get("name") or "?", m.get("food"))
        for m in state.get("party_members") or [] if not m.get("dead")]
    return ", ".join(f"{n} {_hunger_word(f)} (food {f})"
                     for n, f in sorted((w for w in who if _hunger_word(w[1])),
                                        key=lambda w: w[1]))


def _render_view(view: dict) -> str:
    """JSON with one field, or one item of a list, to a line. (Indenting every
    level spent a quarter of the prompt on spaces.) Empty fields are left out."""
    lines = []
    for k, v in view.items():
        if v is None or v == [] or v == {} or v == "":
            continue
        key = json.dumps(k)
        if isinstance(v, list) and len(v) > 1:
            lines.append(key + ": [\n  " + ",\n  ".join(
                json.dumps(x, ensure_ascii=False) for x in v) + "]")
        elif isinstance(v, dict) and k in ("quests", "recalled", "quest_detail", "people_met"):
            lines.append(key + ": " + json.dumps(v, indent=1, ensure_ascii=False))
        else:
            lines.append(key + ": " + json.dumps(v, ensure_ascii=False))
    return "{\n" + ",\n".join(lines) + "\n}"


def format_dialog(state: dict) -> str:
    """Human-readable dialog/characters/objects panel for the thoughts window."""
    lines = []
    amb = state.get("ambient_speech") or []
    if amb:
        lines.append("Overheard:")
        for a in amb[:6]:
            who = a.get("who") or "someone"
            lines.append(f'  {who}: "{a.get("said")}"')
        lines.append("")
    if state.get("conversation_active"):
        lines.append("== CONVERSATION ACTIVE ==")
    npc_text = state.get("npc_text")
    if npc_text:
        lines.append(f"NPC says: {npc_text}")
    answers = state.get("answers") or []
    if answers:
        lines.append("Answers:")
        for i, a in enumerate(answers):
            lines.append(f"  [{i}] {a}")
    _pp = state.get("player") or {}
    _px, _py, _pz = _pp.get("tx", 0), _pp.get("ty", 0), (_pp.get("tz", 0) or 0)
    nearby = state.get("nearby") or []
    if nearby:
        lines.append("")
        lines.append("Characters nearby (absolute tile):")
        for n in nearby[:12]:
            _ax = n.get("tx") if n.get("tx") is not None else _px + n.get("dx", 0)
            _ay = n.get("ty") if n.get("ty") is not None else _py + n.get("dy", 0)
            _az = _pz + (n.get("dz", 0) or 0)
            lines.append(f"  {n.get('name')}  ({_ax},{_ay},{_az})  {_compass(n.get('dx',0), n.get('dy',0))}")
    objects = state.get("objects") or []
    if objects:
        lines.append("")
        lines.append("Objects nearby (absolute tile):")
        for o in objects[:12]:
            _ax = _px + o.get("dx", 0)
            _ay = _py + o.get("dy", 0)
            _az = _pz + (o.get("dz", 0) or 0)
            lines.append(f"  {o.get('name')}  ({_ax},{_ay},{_az})  {_compass(o.get('dx',0), o.get('dy',0))}")
    return "\n".join(lines) if lines else "(nothing notable on screen)"


def parse_reply(text: str, salvage: bool = True) -> tuple[str, dict]:
    """Extract (reason, action) from the model's reply. salvage=False: don't
    guess an action out of a reply that contains none."""
    text = text.strip()
    obj = None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                obj = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                obj = None
        # Repair a TRUNCATED reply (model hit the response token limit mid-JSON,
        # e.g. an over-long "reason" that never closes). Try to salvage the
        # action by extracting a complete "action":{...} object even if the
        # outer object is unterminated.
        if obj is None and start != -1:
            m = re.search(r'"action"\s*:\s*(\{[^{}]*\})', text)
            if m:
                try:
                    act = json.loads(m.group(1))
                    rm = re.search(r'"reason"\s*:\s*"([^"]*)', text)
                    return (rm.group(1) if rm else "(recovered)", act)
                except json.JSONDecodeError:
                    pass
    # SALVAGE a regurgitated action-log reply: some turns the model echoes its
    # own temporal memory back as output - a JSON object whose keys/values are
    # past log lines like "[T658] move toward (1062,2145)" - and runs to the
    # token cap, producing no valid action (seen live as repeated
    # "could not parse reply" -> wait). Rather than waste the turn, pull the
    # FIRST concrete intent out of that text: a "move/go toward (x,y)" tile, or
    # a recognizable action verb. This keeps the agent progressing.
    if salvage and (not isinstance(obj, dict) or ("action" not in obj and "type" not in obj)):
        mt = re.search(r'(?:move|go|goto|walk|head)\w*\s+(?:toward\s+)?\(?\s*(\d{3,5})\s*,\s*(\d{3,5})\s*\)?',
                       text, re.I)
        if mt:
            return ("(guard) salvaged goto from a garbled reply",
                    {"type": "goto", "tx": int(mt.group(1)), "ty": int(mt.group(2))})
        for _verb, _act in (("open", {"type": "open"}),
                            ("loot", {"type": "loot"}),
                            ("look", {"type": "look"}),
                            ("talk", {"type": "talk"}),
                            ("continue", {"type": "continue"})):
            if re.search(rf'\b{_verb}\b', text, re.I):
                return (f"(guard) salvaged {_verb} from a garbled reply", _act)
    if not isinstance(obj, dict):
        return ("(could not parse reply)", {"type": "wait"})
    # Accept the model's rationale under any of the common field names it emits
    # (some models use "reasoning"/"thought"/"rationale" instead of "reason").
    reason = ""
    for _rk in ("reason", "reasoning", "thought", "rationale", "explanation"):
        _rv = obj.get(_rk)
        if isinstance(_rv, str) and _rv.strip():
            reason = _rv.strip()
            break
    action = obj.get("action")
    if not isinstance(action, dict):
        # Maybe the model returned a bare action.
        action = obj if "type" in obj else {"type": "wait"}
    # Some models nest parameters under "params"/"parameters"/"arguments".
    # Flatten them up to the action level so {"type":"move","params":{"dir":"n"}}
    # behaves the same as {"type":"move","dir":"n"}.
    for key in ("params", "parameters", "arguments", "args"):
        nested = action.get(key)
        if isinstance(nested, dict):
            for k, v in nested.items():
                action.setdefault(k, v)
            action.pop(key, None)
    # Normalize the clearer 'press_key' alias to the internal canonical 'key'
    # so all existing type=="key" logic keeps working. (The prompt now presents
    # it as press_key to avoid confusion with a game key-ITEM.)
    if action.get("type") == "press_key":
        action["type"] = "key"

    # ---- Action ALIASING -------------------------------------------------
    # Small models drift to near-miss synonyms for valid actions (e.g.
    # "look_around" instead of "search", or a "direction" key instead of
    # "dir"). Rather than reject these (which wastes a turn and, worse, leaves
    # the agent with no working recovery tool when it's cornered), map the
    # common variants onto the canonical action the engine accepts. This
    # mirrors the existing dx/dy and press_key normalization.
    _t = action.get("type")
    if isinstance(_t, str):
        _TYPE_ALIASES = {
            # "look around / observe" -> the engine's search (it reports what's
            # "look around / observe" -> the driver's own "look" handler (it
            # describes the scene). NOT "search" - search was removed; opening
            # is now the deliberate "open" action.
            "look_around": "look", "lookaround": "look", "look_at": "look",
            "observe": "look", "survey": "look", "scan": "look",
            # movement synonyms
            "walk": "move", "go": "move", "step": "move", "travel": "goto",
            "navigate": "goto", "goto_tile": "goto", "move_to": "goto",
            # item synonyms
            "grab": "take", "get": "take", "pick_up": "pickup", "pick": "pickup",
            # container synonyms: open a specific container/body (reveals
            # contents); "loot" is its own take-all action (do NOT alias it).
            "open_container": "open", "unlock_and_open": "open",
            "take_all": "loot", "empty": "loot", "loot_all": "loot",
            # conversation synonyms
            "reply": "answer", "respond": "answer", "choose": "answer",
            "select": "answer", "ask": "answer",
            # "say"/"speak"/"think"/"note" out of a conversation aren't engine
            # actions - the model is thinking out loud. Treat as a no-op wait so
            # it doesn't burn the turn on an error and can re-plan next turn.
            "say": "wait", "speak": "wait", "think": "wait", "note": "wait",
            "idle": "wait", "rest": "wait", "pause": "wait",
            # misc
            "descend_stairs": "descend", "go_down": "descend",
        }
        _canon = _TYPE_ALIASES.get(_t.lower())
        if _canon:
            action["type"] = _canon

    # Field alias: the engine reads "dir"; models often send "direction" or
    # "heading". Fold them in (without clobbering an explicit "dir").
    for _dkey in ("direction", "heading", "facing"):
        if _dkey in action and "dir" not in action:
            action["dir"] = action.pop(_dkey)
    # Direction VALUE aliases: accept spelled-out compass words.
    _d = action.get("dir")
    if isinstance(_d, str):
        _DIR_WORDS = {
            "north": "n", "south": "s", "east": "e", "west": "w",
            "northeast": "ne", "northwest": "nw",
            "southeast": "se", "southwest": "sw",
            "up": "n", "down": "s", "left": "w", "right": "e",
        }
        action["dir"] = _DIR_WORDS.get(_d.lower(), _d.lower())
    # Shape alias: a "move"/"walk"/"go" with a NAMED target but no dir/tx is
    # really a goto-by-name (the engine resolves the name to a tile and its
    # z-aware pathfinder walks/climbs there). Seen live: {"type":"move",
    # "name":"stairs"} was rejected as a bad direction. Route it to goto.
    if (action.get("type") == "move" and action.get("name")
            and not action.get("dir")
            and action.get("tx") is None and action.get("ty") is None):
        action["type"] = "goto"
    # Field alias: "give" names its item "item", the other item actions use
    # "name". {"type":"use","item":"beef"} reached the engine without a name and
    # silently used the floor instead.
    if (action.get("type") in ("use", "take", "pickup", "drop", "equip", "read")
            and action.get("item") and not action.get("name")):
        action["name"] = action.pop("item")
    # A player double-clicks a book or a sign and reads it. "use" opened it on
    # the screen and told nothing; "read" brings back the words.
    if (action.get("type") == "use" and not action.get("on") and action.get("tx") is not None
            and re.fullmatch(r"(book|sign|plaque|document|tombstone|monolith|note|letter|scroll)s?",
                             str(action.get("name") or "").strip().lower())):
        action["type"] = "read"
    # Only "take" looks at the spot named for a thing.
    if action.get("type") == "pickup" and action.get("tx") is not None:
        action["type"] = "take"
    if action.get("type") == "combat" and action.get("on") is not None:
        action["on"] = int(str(action["on"]).strip().lower() in ("true", "1", "on", "yes"))
    # "torch x5" is how a container lists five of them.
    for _nkey in ("name", "item"):
        if isinstance(action.get(_nkey), str):
            action[_nkey] = re.sub(r" x\d+$", "", action[_nkey])
    if action.get("type") == "answer" and not any(
            k in action for k in ("text", "index", "number")):
        for _akey in ("value", "answer", "option", "choice", "topic", "say", "name"):
            if isinstance(action.get(_akey), str) and action[_akey]:
                action["text"] = action.pop(_akey)
                break
    for k in ("wade", "tread"):
        if isinstance(action.get(k), bool):
            action[k] = int(action[k])
    # "talk" without a name goes to whoever is nearest: {"type":"talk",
    # "npc":"Rutherford"} had the waitress answer.
    if action.get("type") == "talk" and not action.get("name"):
        for _nkey in ("npc", "who", "person", "target", "to"):
            if isinstance(action.get(_nkey), str) and action[_nkey]:
                action["name"] = action.pop(_nkey)
                break
    return (reason, action)


def _delta_to_dir(dx: int, dy: int) -> str:
    """Map a tile delta to a compass dir for the move action (north = -y).
    Fallback only; the normal path sends absolute tile tx/ty."""
    ns = "n" if dy < 0 else ("s" if dy > 0 else "")
    ew = "e" if dx > 0 else ("w" if dx < 0 else "")
    return (ns + ew) or "n"


def _compass(dx: int, dy: int) -> str:
    """Short direction+distance hint (e.g. 'NE 5') to accompany an absolute tile,
    for spatial intuition. Coordinates are the source of truth; this is a hint."""
    ns = "N" if dy < 0 else ("S" if dy > 0 else "")
    ew = "E" if dx > 0 else ("W" if dx < 0 else "")
    # Mostly along one axis -> the plain cardinal (1 east + 6 south is "S").
    if abs(dy) >= 3 * abs(dx):
        ew = ""
    elif abs(dx) >= 3 * abs(dy):
        ns = ""
    d = (ns + ew) or "here"
    return f"{d} {abs(dx) + abs(dy)}" if d != "here" else "here"


def _where(px: int, py: int, dx: int, dy: int) -> str:
    """Describe a position both as a compass direction+distance AND its absolute
    tile coordinate, so it matches the map grid and can be used with goto."""
    ns = "north" if dy < 0 else ("south" if dy > 0 else "")
    ew = "east" if dx > 0 else ("west" if dx < 0 else "")
    d = (ns + ew) or "here"
    dist = abs(dx) + abs(dy)
    near = "adjacent" if dist <= 1 else ("close" if dist <= 4 else ("nearby" if dist <= 10 else "far"))
    tx, ty = px + dx, py + dy
    where = "right here" if d == "here" else f"{near} to the {d}"
    return f"{where} at ({tx},{ty})"


def _explain_open_failure(state: dict, action: dict) -> str:
    """Turn the engine's generic 'nothing to open there' into the actual
    reason, using what's visible: too far away, or not an openable thing."""
    nm = str(action.get("name") or "").lower().strip()
    if not nm:
        return ""
    for o in (state.get("objects") or []):
        on = (o.get("name") or "").lower()
        if not on or not (nm in on or on in nm) or "door" in on:
            continue        # (doors, which do open, are looked at below)
        dist = max(abs(o.get("dx", 0)), abs(o.get("dy", 0)))
        pp = state.get("player") or {}
        where = f"({pp.get('tx', 0) + o.get('dx', 0)},{pp.get('ty', 0) + o.get('dy', 0)})"
        if not (o.get("container") or o.get("body")):
            return (f"the {o.get('name')} at {where} can't be opened: only "
                    "containers, bodies and doors open")
        if dist > 1:
            return (f"the {o.get('name')} is {dist} tiles away at {where}; you "
                    "must stand right next to it to open it")
        return ""
    if "door" in nm:
        doors = state.get("doors") or []
        if doors:
            d = min(doors, key=lambda d: max(abs(d.get("dx", 0)), abs(d.get("dy", 0))))
            dist = max(abs(d.get("dx", 0)), abs(d.get("dy", 0)))
            if dist > 1:
                return (f"the nearest door is {dist} tiles away; you must stand "
                        "right next to a door to open it")
    return ""


# Names the engine's read action treats as readable in the world (signs etc.)
# plus the documents it can read from your pack.
_READABLE_WORDS = ("sign", "plaque", "placard", "marker", "tombstone", "grave",
                   "book", "scroll", "note", "letter", "journal", "diary")


def _tiles(d: int) -> str:
    return f" ({d} tile{'s' if d != 1 else ''})"


def _examine_view(state: dict, name: str, exult=None) -> dict:
    """A close look at one visible thing or person: what it is, whether it
    opens, and what lies within a few tiles of it."""
    pp = state.get("player") or {}
    px, py = pp.get("tx", 0), pp.get("ty", 0)
    things = [dict(o, _kind="object") for o in (state.get("objects") or [])]
    things += [dict(n, _kind="person") for n in (state.get("nearby") or [])]
    nm = name.lower()
    matches = [t for t in things if (t.get("name") or "").lower()
               and (nm in t["name"].lower() or t["name"].lower() in nm)]
    if not nm or not matches:
        seen = sorted({t.get("name") for t in things if t.get("name")})
        return {"found": False, "name": name,
                "note": f"You can't see '{name}' right now. Things you can see: "
                        + ", ".join(seen[:25])}
    t = min(matches, key=lambda t: max(abs(t.get("dx", 99)), abs(t.get("dy", 99))))
    tdx, tdy = t.get("dx", 0), t.get("dy", 0)
    it_says = ""
    if t["_kind"] == "person":
        what = "a dead person" if t.get("dead") else "a person or creature"
    elif t.get("body"):
        what = "a body you can open to see what it carries"
    elif t.get("corpse"):
        what = "a body with nothing on it to take"
    elif t.get("container"):
        what = "a container you can open"
    elif any(w in t["name"].lower() for w in ("portcullis", "gateway")) or (
            "gate" in t["name"].lower() and "fence" not in t["name"].lower()):
        what = "a gate" + _tip(". If you can't walk through it, it's closed - walking at "
                "it or 'use' won't open it. Gates are opened by whoever controls "
                "them: a guard, or a lever/winch nearby. Look for one, or find "
                "out what they need from you.")
    elif any(w in t["name"].lower() for w in _READABLE_WORDS):
        d = max(abs(tdx), abs(tdy))
        what = "something with writing on it"
        # Looking closely at a sign means reading it: include the text (the
        # game's read works within 4 tiles). The model reliably walks up to a
        # sign "to read it" but then doesn't call read.
        blank = False
        if exult is not None and d <= 4:
            try:
                r = exult.act({"type": "read", "name": t["name"]})
                if isinstance(r, dict) and r.get("ok"):
                    it_says = (r.get("text") or "").strip()
                    blank = not it_says
            except Exception:
                pass
        if blank:
            # Shop signs are pictures (a horse over the stables door): there
            # is nothing to read, and the model kept walking back to try.
            what = ("a sign with no writing on it (just a picture - it shows what the "
                    "building is" + _tip(": use screenshot to see it") + ")")
        elif not it_says:
            what += _tip(f" - use read {{\"name\":\"{t['name']}\"}} to see what it says"
                     + ("" if d <= 4 else " (get within 4 tiles first)"))
    else:
        what = "an object; it has nothing inside to open"
    near = []
    for o in things:
        if o is t or not o.get("name"):
            continue
        ox, oy = o.get("dx", 0) - tdx, o.get("dy", 0) - tdy
        d = max(abs(ox), abs(oy))
        if d <= 4:
            near.append((d, o["_kind"] == "object", o["name"],
                         f"{o['name']} {_dir_word(ox, oy) if d else 'on the same spot'}"
                            f"{_tiles(d) if d else ''} at "
                            f"({px + o.get('dx', 0)},{py + o.get('dy', 0)})"))
    near.sort(key=lambda e: e[0])
    return {
        "found": True,
        "name": t["name"],
        "at": [px + tdx, py + tdy],
        "from_you": f"{_tiles(max(abs(tdx), abs(tdy))).strip(' ()')} {_dir_word(tdx, tdy)}",
        "what_it_is": what,
        **({"it_says": it_says} if it_says else {}),
        "right_around_it": [e[3] for e in near[:12]] or ["nothing notable"],
        # for memory only (people wander off); stripped before the model sees it
        "_objects_near": [e[2] for e in near[:12] if e[1]],
        "_is_person": t["_kind"] == "person",
    }


_COMPASS = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0),
            "ne": (1, -1), "nw": (-1, -1), "se": (1, 1), "sw": (-1, 1)}


def _road_ahead(state: dict, heading):
    """The next point along the road near you, going roughly `heading` (dx,dy):
    as far along it as you can see. A country road here is a pair of wheel
    ruts with dirt between, a few tiles wide, and it bends - so "the road" is
    the big connected band of road tiles (gaps of a tile or two bridged), and
    "ahead" is the far end of it that is not behind you. None if there is no
    real road within ~25 tiles or it does not go on that way."""
    rows = (state.get("road_grid") or "").split("\n")
    if not rows or not rows[0]:
        return None
    ry, rx = len(rows) // 2, len(rows[0]) // 2
    road = {(x - rx, y - ry) for y, row in enumerate(rows)
            for x, ch in enumerate(row) if ch in "=-"}
    if not road:
        return None
    # connected bands, bridging 2-tile gaps (the strip between the ruts)
    left, comps = set(road), []
    while left:
        st = left.pop()
        comp, stack = {st}, [st]
        while stack:
            x, y = stack.pop()
            for i in range(-2, 3):
                for j in range(-2, 3):
                    t = (x + i, y + j)
                    if t in left:
                        left.discard(t)
                        comp.add(t)
                        stack.append(t)
        if len(comp) >= 12:           # a road, not a bare patch
            comps.append(comp)
    if not comps:
        return None
    dist = lambda t: max(abs(t[0]), abs(t[1]))
    comp = min(comps, key=lambda c: min(dist(t) for t in c))
    near = min(comp, key=dist)
    if dist(near) > 25:
        return None
    reach = _reachable_offsets(state)
    hn = (heading[0] ** 2 + heading[1] ** 2) ** 0.5 or 1.0
    best, best_score = None, 0.0
    for t in comp:
        if reach is not None and t not in reach:
            continue
        d = (t[0] ** 2 + t[1] ** 2) ** 0.5
        if d < 5:
            continue
        along = (t[0] * heading[0] + t[1] * heading[1]) / hn
        if along < -0.2 * d:          # behind you
            continue
        score = d + 0.5 * along       # far, and preferably the way you face
        if score > best_score:
            best, best_score = t, score
    if best is None:
        # not on it yet (or it only runs behind): step onto the road first
        return near if dist(near) > 2 else None
    return best


def _explore_target(state: dict, kb, direction: str = "", heading=None):
    """Where to explore next: the nearest BUILDING not entered yet (that's how
    a person searches a town for someone), else the centre of the nearest map
    cell not yet explored. Optionally only in a compass direction."""
    p = state.get("player") or {}
    if kb is None or p.get("tx") is None:
        return None
    _want = _COMPASS.get((direction or "").lower().strip())
    _cands = []
    for r in getattr(kb, "buildings", {}).values():
        if r.get("visited") or r.get("explore_failed"):
            continue
        # Tried twice already and still not inside: stop sending the agent
        # there (it stood beside a 5x6 "building" - a tree canopy - while
        # explore picked it turn after turn). Too small to be a house: skip.
        if r.get("explore_tries", 0) >= 2 or kb.is_not_a_building(r):
            continue
        if min(r.get("x1", 0) - r.get("x0", 0), r.get("y1", 0) - r.get("y0", 0)) < 5:
            continue
        tx, ty = kb.building_target(r, p["tx"], p["ty"])
        dx, dy = tx - p["tx"], ty - p["ty"]
        if _want:
            # Really in that direction (within ~50 degrees), not merely "not
            # behind you": explore nw went 13 west / 4 SOUTH to the nearest
            # door, every time.
            _n = ((dx * dx + dy * dy) ** 0.5) * ((_want[0] ** 2 + _want[1] ** 2) ** 0.5)
            # ...and near. "explore s" from the NW corner picked a building
            # 60 east / 56 south (back in the town centre) because it was the
            # only un-entered one "southward"; with a direction given, ground
            # that way (below) beats a far, off-axis building.
            if (_n == 0 or (dx * _want[0] + dy * _want[1]) / _n < 0.8
                    or max(abs(dx), abs(dy)) > 45):
                continue
        _cands.append((max(abs(dx), abs(dy)), tx, ty, r["id"]))
    if _cands:
        _cands.sort()
        _r = kb.buildings.get(_cands[0][3]) if hasattr(kb, "buildings") else None
        if isinstance(_r, dict):
            _r["explore_tries"] = _r.get("explore_tries", 0) + 1
        return (_cands[0][1], _cands[0][2])
    if _want and not state.get("indoors"):
        # Out on a road: "explore north" means follow the road north, as a
        # traveller would - not a bee-line across country (which walked the
        # agent off the Britain road into a poison swamp).
        _rt = _road_ahead(state, heading or _want)
        if _rt:
            state["_explore_road"] = True
            return (p["tx"] + _rt[0], p["ty"] + _rt[1])
    if _want and state.get("indoors"):
        # Indoors, "explore north" means go out and on northward - not shuffle
        # one map cell at a time through the rooms of the house you are in
        # (three turns to cross the Britain healer's, 8 tiles each).
        _here = [r for r in getattr(kb, "buildings", {}).values()
                 if r["x0"] <= p["tx"] <= r["x1"] and r["y0"] <= p["ty"] <= r["y1"]]
        _tries = state.get("_explore_out_tries", 0)
        if _here and _tries == 0:
            _b = max(_here, key=lambda r: (r["x1"] - r["x0"]) * (r["y1"] - r["y0"]))
            _ox = (_b["x1"] + 6 if _want[0] > 0 else _b["x0"] - 6 if _want[0] < 0 else p["tx"])
            _oy = (_b["y1"] + 6 if _want[1] > 0 else _b["y0"] - 6 if _want[1] < 0 else p["ty"])
            return (_ox, _oy)
    cell = kb.MAP_CELL
    cx, cy = p["tx"] // cell, p["ty"] // cell
    seen = set(kb.visited_cells.get("world", []))
    want = _COMPASS.get((direction or "").lower().strip())
    for r in range(1, 13):
        ring = [(i, j) for i in range(-r, r + 1) for j in range(-r, r + 1)
                if max(abs(i), abs(j)) == r]
        if want:
            ring = [(i, j) for i, j in ring
                    if i * want[0] + j * want[1] > 0
                    and (want[0] == 0 or i * want[0] >= 0)
                    and (want[1] == 0 or j * want[1] >= 0)]
            # most directly in that direction first
            ring.sort(key=lambda ij: -(ij[0] * want[0] + ij[1] * want[1]) / (abs(ij[0]) + abs(ij[1])))
        for i, j in ring:
            if f"{cx + i},{cy + j}" not in seen:
                return ((cx + i) * cell + cell // 2, (cy + j) * cell + cell // 2)
    return None


def _offer_screenshot(session: dict, args, step: int, why: str) -> None:
    """When the agent looks lost, attach a screenshot to its next turn - it
    almost never asks for one itself (0 in 220 turns). At most every 8 turns."""
    if not _ADVICE or not getattr(args, "vision", False) or session is None:
        return
    if step - session.get("auto_shot_step", -99) < 8:
        return
    session["auto_shot_step"] = step
    session["want_screenshot"] = True
    session["auto_shot_why"] = why


def _capture_screen(exult):
    """Ask the game for a fresh screenshot; return [base64 PNG] or None."""
    try:
        r = exult.request({"cmd": "screenshot"})
        path = r.get("path") if isinstance(r, dict) else None
        if r.get("ok") and path and os.path.isfile(path):
            with open(path, "rb") as f:
                return [base64.b64encode(f.read()).decode("ascii")]
    except Exception:
        pass
    return None


def _hand_examine(session: dict, kb, ex: dict, step: int) -> None:
    """Show an examine result next turn AND keep what it found in memory, so
    the agent doesn't walk back to re-examine the same victim/sign later."""
    objs_near = ex.pop("_objects_near", [])
    is_person = ex.pop("_is_person", False)
    session["examined"] = ex
    if not ex.get("found") or kb is None or is_person:
        return    # people move; a remembered spot for them goes stale
    at = ex.get("at") or ["?", "?"]
    text = f"{ex['name']} at ({at[0]},{at[1]}): {ex.get('what_it_is', '')}"
    if ex.get("it_says"):
        text += f'; it says "{ex["it_says"]}"'
    # Only things that stay put - people and companions wander off.
    if objs_near:
        text += "; near it: " + ", ".join(objs_near[:5])
    kb.note_read(text)


_LOCAL_MAP_LEGEND = {
    "@": "you",
    "C": "a companion in your party",
    "&": "another person or a creature",
    "b": "a body that holds something",
    "x": "a body that holds nothing",
    "n": "a container",
    "*": "a loose item",
    "E": "stairs, a ladder or a trapdoor",
    "G": "a gate",
    "+": "a closed door",
    "/": "an open door",
    ".": "ground you can walk to",
    "%": "swamp you can walk to; it poisons",
    "!": "caltrops, fire or the like: you can walk there, and it hurts",
    ":": "open ground, but no way to it within this view",
    ">": "a floor above yours that you can walk up to",
    "<": "a floor below yours that you can walk down to",
    "v": "open air, ground below",
    "W": "wall or window",
    "^": "cliff, mountain, cave rock or boulder",
    "T": "tree or bush",
    "o": "furniture or another solid thing",
    "=": "fence or rail",
    "~": "water",
    "#": "blocked, by nothing that has a name",
}
_BOUNDS = {"^": "rock", "~": "water", "W": "walls", "T": "trees", "=": "a fence", "o": "furniture",
           ":": "ground that cannot be reached", "v": "a drop", ">": "a higher floor",
           "<": "a lower floor", "#": "something without a name", "+": "a closed door"}


def _local_map_view(sv: dict, kb=None) -> dict:
    """The game's survey of the view, with its legend (for the local_map tool)."""
    if not isinstance(sv, dict) or not sv.get("ok"):
        return {"error": (sv or {}).get("error", "no map")}
    rows = sv["grid"].split("\n")
    used = set("".join(rows))
    solid = [n.strip() for n, c in sorted((sv.get("solid") or {}).items(), key=lambda nc: -nc[1])
             if c > 1 and not n.startswith("shape ")][:6]
    ways = []
    if kb is not None:
        c = kb.MAP_CELL
        walked = kb.area_window(sv["tx0"], sv["ty0"])["walked"]
    off = {"north": (0, -1), "south": (0, 1), "west": (-1, 0), "east": (1, 0)}
    for w in sv.get("ways_out") or []:
        (ax, ay), (bx, by) = w["from"], w["to"]
        line = (f"{w['side']}: open at ({ax},{ay})" if (ax, ay) == (bx, by)
                else f"{w['side']}: open from ({ax},{ay}) to ({bx},{by})")
        if kb is not None:
            # A few squares further on: been there?
            dx, dy = off[w["side"]]
            on = {((x + dx * c * k) // c, (y + dy * c * k) // c)
                  for x, y in ((ax, ay), ((ax + bx) // 2, (ay + by) // 2), (bx, by)) for k in (1, 2, 3)}
            line += "; you have walked there" if on & walked else "; unexplored"
        ways.append(line)
    for side, kinds in (sv.get("shut") or {}).items():
        what = [_BOUNDS[k] for k in kinds if k in _BOUNDS]
        ways.append(f"{side}: no way out in view" + (", blocked by " + " and ".join(what[:2]) if what else ""))
    if not sv.get("ways_out"):
        ways.append("The ground you can walk to ends within this view"
                    + (", unless a door opens." if "+" in used else "."))
    stairs = []
    for s in sv.get("stairs") or []:
        to = [z for z in s.get("walk_to") or []]
        line = f"{s['name']} at ({s['tx']},{s['ty']}), height {s['tz']} to {s['top']}"
        known = (kb.stairs_to.get(f"{s['tx']},{s['ty']}") if kb is not None else None)
        if known:
            line += f"; using it took you to ({known[0]},{known[1]}), height {known[2]}"
        elif len(to) > 1:
            line += "; on foot they join the floors at height " + " and ".join(map(str, to))
        elif not to:
            line += "; no way to them in view"
        else:
            line += f"; the floor at height {to[0]} is all that can be walked to about them"
        stairs.append(line)
    return {
        "rows": rows,
        "legend": {k: v + (": " + ", ".join(solid) if k == "o" and solid else "")
                   for k, v in _LOCAL_MAP_LEGEND.items() if k in used},
        "tiles": (f"One character is one tile, north up. Row r, column c is tile "
                  f"({sv['tx0']}+c, {sv['ty0']}+r). Drawn at your height, {sv['tz']}."),
        "ways_out": ways,
        **({"stairs": stairs} if stairs else {}),
        **({"on_other_floors": [f"{o['name']} ({o['tx']},{o['ty']}), height {o['tz']}, "
                                + ("above" if o["above"] else "below") + " you"
                                for o in sv["other_floors"]]} if sv.get("other_floors") else {}),
    }


def _other_floor(tz, mine) -> dict:
    """For a person or thing that is not on your floor (one is 5 high)."""
    a, b = (tz or 0) // 5, (mine or 0) // 5
    return {} if a == b else {"floor": "above yours" if a > b else "below yours"}


def describe_scene(state: dict, kb=None) -> str:
    """A detailed natural-language description of what the Avatar sees now,
    built from the same observation data. General - narrates whatever is present
    (setting, characters, items, doors/exits, map features)."""
    from collections import Counter
    p = state.get("player") or {}
    px, py = p.get("tx", 0), p.get("ty", 0)
    lines = [f"You are at ({px},{py})."]
    if state.get("in_dungeon"):
        lines.append("You are inside a dungeon/enclosed space.")
    if state.get("in_combat"):
        lines.append("You are in COMBAT.")

    nearby = state.get("nearby") or []
    if nearby:
        lines.append("\nPeople and creatures you can see:")
        for n in nearby[:12]:
            who = n.get("name", "someone")
            tag = " (your companion)" if n.get("in_party") else ""
            dead = " - dead" if n.get("dead") else ""
            note = ""
            if kb is not None:
                note = f" [{kb.talk_status(who)}]"
                last = (kb.npcs.get(who, {}).get("notes") or [""])[-1]
                if last:
                    note += f' - last said: "{last[:60]}"'
            lines.append(f"  - {who}{tag}{dead}, {_where(px, py, n.get('dx',0), n.get('dy',0))}{note}")

    objects = state.get("objects") or []
    if objects:
        lines.append("\nObjects and items on the ground:")
        names = Counter(o.get("name") for o in objects if o.get("name"))
        for o in objects[:14]:
            nm = o.get("name")
            cnt = names.get(nm, 1)
            multi = f" (you see {cnt} of these nearby)" if cnt > 1 else ""
            body = " - a body you can open" if o.get("body") else ""
            lines.append(f"  - {nm}, {_where(px, py, o.get('dx',0), o.get('dy',0))}{body}{multi}")

    doors = state.get("doors") or []
    if doors:
        lines.append("\nDoors/exits nearby:")
        for d in doors[:8]:
            stt = _door_state(d)
            lines.append(f"  - a {stt} door {_where(px, py, d.get('dx',0), d.get('dy',0))}")

    grid = state.get("grid") or ""
    counts = {}
    for ch in grid:
        if ch not in "\n.@":
            counts[ch] = counts.get(ch, 0) + 1
    feat = {"W": "walls/buildings", "=": "fences/gates",
            "~": "water", "n": "containers", "#": "blocked areas"}
    present = [feat[c] for c in counts if c in feat and counts[c] >= 2]
    if present:
        lines.append("\nThe surroundings include: " + ", ".join(present) + ".")

    return "\n".join(lines)


def scripted_reply(step: int, state: dict) -> tuple[str, dict]:
    """Deterministic policy used by --dry-run (no Ollama needed)."""
    if state.get("conversation_active") and state.get("answers"):
        return ("Conversation active; picking first answer.", {"type": "answer", "index": 0})
    if state.get("npc_text") and not state.get("answers"):
        return ("NPC talking; advancing text.", {"type": "continue"})
    dirs = ["n", "e", "s", "w"]
    d = dirs[step % len(dirs)]
    return (f"Exploring; moving {d}.", {"type": "move", "dir": d})


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _find_exult_exe(explicit: str | None) -> str | None:
    """Locate Exult.exe: explicit path, else repo root above tools/llm_agent."""
    if explicit and os.path.isfile(explicit):
        return explicit
    here = os.path.dirname(os.path.abspath(__file__))       # tools/llm_agent
    repo = os.path.abspath(os.path.join(here, os.pardir, os.pardir))
    for name in ("Exult.exe", "exult.exe", "exult"):
        cand = os.path.join(repo, name)
        if os.path.isfile(cand):
            return cand
    return None


def ensure_exult_running(args) -> subprocess.Popen | None:
    """If the bridge port isn't open, launch Exult and wait for it. Returns the
    process we started (so we can shut it down), or None if it was already up."""
    if _port_open(args.host, args.port):
        print(f"[+] Exult already listening on {args.host}:{args.port}")
        return None
    if args.no_launch:
        raise ConnectionError(
            f"Exult not running on {args.host}:{args.port} and --no-launch set")

    exe = _find_exult_exe(args.exult_exe)
    if not exe:
        raise FileNotFoundError(
            "Could not find Exult.exe. Pass --exult-exe <path> or start Exult "
            "manually with: Exult.exe --bg --nomenu --llmagent")

    cwd = os.path.dirname(exe)
    cmd = [exe, "--bg", "--nomenu", "--llmagent"]
    if args.port != 45999:
        cmd += ["--llmagent-port", str(args.port)]
    print(f"[+] Launching Exult: {' '.join(cmd)}")
    out = open(os.path.join(cwd, "run_out.log"), "w")
    err = open(os.path.join(cwd, "run_err.log"), "w")
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=out, stderr=err)

    # Wait for the bridge to come up (Exult loads data, then opens the port).
    for _ in range(60):
        if _port_open(args.host, args.port):
            print(f"[+] Exult bridge is up on {args.host}:{args.port}")
            return proc
        if proc.poll() is not None:
            raise RuntimeError(
                f"Exult exited during startup (code {proc.returncode}); "
                f"see {cwd}\\run_err.log")
        time.sleep(1.0)
    raise TimeoutError("Exult did not open the agent port within 60s")


META_TOOLS = {"add_quest", "update_quest", "note_npc", "add_topic"}
# Tools the driver answers itself (never sent to the game).
_DRIVER_TOOLS = META_TOOLS | {"look", "map", "annotate", "mark", "local_map", "examine",
                              "recall", "quests", "screenshot"}


def _apply_meta(action: dict, kb: "KnowledgeBase") -> str:
    """Apply a journal meta-tool to the knowledge base. Returns a short note."""
    t = action.get("type")
    if t == "add_quest":
        qid = kb.add_quest(
            title=action.get("title", "quest"),
            priority=action.get("priority", 5),
            notes=action.get("notes", ""),
            depends_on=action.get("depends_on"),
            status=action.get("status", "active"))
        return f"added quest '{qid}'"
    if t == "update_quest":
        qid = action.get("id") or action.get("title", "")
        status = action.get("status")
        kb.update_quest(
            qid,
            status=status,
            priority=action.get("priority"),
            notes=action.get("notes"),
            depends_on=action.get("depends_on"),
            title=action.get("title"))
        # Only COMPLETING a quest counts as progress worth revisiting NPCs for.
        if status == "done":
            kb.reset_talk_gate()
        return f"updated quest '{qid}'"
    if t == "note_npc":
        kb.note_npc(action.get("name", ""), action.get("note", ""))
        return f"noted NPC '{action.get('name','')}'"
    if t == "add_topic":
        _tn = action.get("topic") or action.get("name") or ""
        kb.add_topic(_tn, str(action.get("note", "")),
                     getattr(kb, "current_turn", 0))
        return f"recorded topic '{_tn}'"
    return "no-op"


def _pursue_focus_quest(state: dict, kb: "KnowledgeBase"):
    """Turn the highest-priority actionable quest into a concrete action:
    if its NPC is nearby -> talk to them; else -> goto their last-known
    position. Returns (action, reason) or (None, None) if not applicable."""
    party = {n.get("name") for n in (state.get("nearby") or []) if n.get("in_party")}
    qv = kb.quest_view()
    known_npcs = list(kb.npcs.keys())
    for focus in qv.get("open", []):
        if not focus:
            continue
        npc = focus.get("npc")
        # If the quest has no explicit npc, try to infer one from its title by
        # matching a known NPC name (e.g. "Speak to Mayor Finnigan" -> Finnigan).
        # gemma often names the NPC in the title but not the npc field.
        if not npc:
            title = (focus.get("title") or "")
            for kn in known_npcs:
                if kn and kn.lower() in title.lower() and kn.lower() not in (
                        "dog", "cat", "horse", "sheep", "fox"):
                    npc = kn
                    break
        if not npc or npc in party:
            continue
        # Is the quest's NPC visible right now?
        seen = False
        for n in (state.get("nearby") or []):
            if n.get("name") == npc and not n.get("dead"):
                seen = True
                if kb.talk_status(npc) != "exhausted":
                    return ({"type": "talk", "name": npc},
                            f"(quest) pursuing '{focus.get('title')}': talk {npc}")
                break
        if not seen:
            pos = kb.npc_last_pos(npc)
            if pos and pos[0] is not None:
                p = state.get("player") or {}
                # If we're already essentially at their last-known spot but they
                # aren't here, that info is stale - don't goto our own tile in a
                # loop; skip to the next quest / exploration instead.
                if abs(pos[0] - p.get("tx", 0)) + abs(pos[1] - p.get("ty", 0)) <= 2:
                    continue
                return ({"type": "goto", "tx": pos[0], "ty": pos[1]},
                        f"(quest) pursuing '{focus.get('title')}': goto {npc}")
    return None, None


def _grid_center(rows):
    """Center (cx, cy) of an @-centered grid, derived from its actual size so it
    works regardless of the rx/ry the engine chose for the visible window."""
    cy = len(rows) // 2 if rows else 12
    cx = (len(rows[0]) // 2) if rows and rows[0] else 12
    return cx, cy


def _explore_far(state: dict, session: dict, wedged: bool) -> dict:
    """Pick a distant goto target in a direction that is actually OPEN on the
    grid (avoid heading into ocean/walls). When wedged, rotate to a brand-new
    direction each turn until we break free."""
    p = state.get("player") or {}
    tx, ty = p.get("tx", 0), p.get("ty", 0)
    rows = (state.get("grid") or "").split("\n")
    cx, cy = _grid_center(rows)

    def openness(dx, dy):
        score = 0
        for r in range(1, 10):
            x, y = cx + dx * r, cy + dy * r
            if 0 <= y < len(rows) and 0 <= x < len(rows[y]):
                ch = rows[y][x]
                if ch in ".&C*xb/nE+":
                    score += 1
                elif ch in "#~=":
                    break
        return score

    dirs = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0),
            "ne": (1, -1), "nw": (-1, -1), "se": (1, 1), "sw": (-1, 1)}
    tried = session.setdefault("failed_dirs", set())
    # Anti-oscillation: remember the last few explore targets and avoid picking
    # a direction that lands ~back where we just were (this caused a two-tile
    # A<->B ping-pong when the guard re-explored every turn).
    recent_targets = session.setdefault("explore_recent", [])
    ranked = sorted(dirs.items(), key=lambda kv: -openness(*kv[1]))

    def _lands_on_recent(dx, dy):
        t = (tx + dx * 6, ty + dy * 6)
        return any(abs(t[0] - rx) + abs(t[1] - ry) <= 3 for (rx, ry) in recent_targets)

    choice = None
    for name, (dx, dy) in ranked:
        if wedged and name in tried:
            continue
        if _lands_on_recent(dx, dy):
            continue
        if openness(dx, dy) >= 3:
            choice = (name, dx, dy)
            break
    # Relax the recent-target filter if everything was filtered out.
    if not choice:
        for name, (dx, dy) in ranked:
            if wedged and name in tried:
                continue
            if openness(dx, dy) >= 3:
                choice = (name, dx, dy)
                break
    if not choice and ranked:
        name, (dx, dy) = ranked[0]
        choice = (name, dx, dy)
    name, dx, dy = choice
    if wedged:
        tried.add(name)
        if len(tried) >= 6:
            tried.clear()
    else:
        tried.clear()
    # EXPLORE TOWARD THE UNKNOWN: if we have a fog-of-war bearing toward the
    # least-explored direction AND that direction is reasonably open on the
    # visible grid, prefer it and commit a LONGER hop (15 tiles) - this actually
    # leaves the current pocket to discover new buildings, instead of a timid
    # 6-tile shuffle in the most-open VISIBLE direction (which just circles a
    # walled enclosure). Falls back to the openness choice otherwise.
    _bearing = session.get("explore_bearing")
    _hop = 6
    if _bearing:
        _bdx, _bdy = _bearing
        # Only take the unexplored bearing if it isn't walled off immediately.
        if openness(_bdx, _bdy) >= 2 and not _lands_on_recent(_bdx, _bdy):
            dx, dy = _bdx, _bdy
            _hop = 15
    target = {"type": "goto", "tx": tx + dx * _hop, "ty": ty + dy * _hop}
    recent_targets.append((target["tx"], target["ty"]))
    if len(recent_targets) > 5:
        del recent_targets[0]
    return target


def _only_fierce(n: dict) -> bool:
    """Evil or wild by nature, but not out for anybody now: giant bees at their
    comb were shot on sight because they bore the same mark as attackers."""
    return bool(n.get("hostile") and not n.get("attacking") and n.get("condition") != "hostile")


def _enemy_near(state: dict) -> bool:
    """Someone awake is attacking one of us, or hostile and within a few steps."""
    ours = {"you"} | {m.get("name") for m in state.get("party_members") or []}
    return any(not n.get("in_party") and not n.get("dead")
               and n.get("condition") not in ("sleeping", "paralyzed")
               and (n.get("attacking") in ours or n.get("hostile"))
               and max(abs(n.get("dx", 99)), abs(n.get("dy", 99)))
               <= (24 if n.get("attacking") in ours else 14)
               for n in state.get("nearby") or [])


def _do_turn(args, window, ollama, exult, step, recent_positions, kb, session) -> None:
    state = exult.observe()
    # A far-off place is on screen (orrery viewer, crystal ball). It puts itself
    # away after a few seconds; till then there is nothing to do.
    for _ in range(15):
        if not state.get("viewing"):
            break
        time.sleep(1)
        state = exult.observe()
    # Enemies at hand: time stands still while the model thinks, and runs on when
    # its action arrives. Thirteen seconds of thought cost us two companions.
    if not state.get("conversation_in_progress") and (state.get("held") or _enemy_near(state)):
        _why = state.get("held_why")
        exult.act({"type": "hold"})
        state = exult.observe()
        if _why and not session.get("last_bump"):
            session["last_bump"] = f"{_why}! Time stands still until you act."
    try:
        _apply_perception(state, kb, session)
    except Exception as _pe:
        print(f"[{step:03d}] perception pass failed: {_pe!r}")
    # Speech pages heard since the model last chose something, joined, so it
    # reads the whole speech at once (see the auto-paging at the model call).
    if state.get("conversation_in_progress"):
        _pages = session.setdefault("speech_pages", [])
        _t = (state.get("npc_text") or "").strip()
        _aside = _companion_speaking(state, session.get("current_npc"))
        if _t and _aside:
            _t = f"[{_aside}, your companion:] {_t}"
        if _t and _t not in _pages:
            _pages.append(_t)
        if len(_pages) > 1 or _aside:
            state["_speech_so_far"] = " ".join(_pages)
    else:
        # The talk is over. Anything said on the way out that the model has not
        # read yet (the Mayor's "the password is Blackbird" came after its last
        # answer, and it never saw it) is shown once.
        _unread = [t for t in session.get("speech_pages") or []
                   if t not in (session.get("speech_shown") or [])]
        if _unread:
            state["_parting_words"] = " ".join(_unread)
        session["speech_pages"] = []
        session["speech_shown"] = []
    if state.get("map_open"):
        _mp = state.get("map_image")
        if getattr(args, "vision", False) and _mp and os.path.isfile(_mp) \
                and not session.get("map_seen"):
            try:
                with open(_mp, "rb") as _f:
                    session["map_image"] = base64.b64encode(_f.read()).decode("ascii")
            except Exception:
                pass
        session["map_seen"] = True
        state["_map_pictured"] = bool(getattr(args, "vision", False))
    else:
        session["map_seen"] = False
    # Per-turn frame capture for streaming. The bridge accepts ONE client at a
    # time, so a separate stream process cannot pull screenshots while the
    # driver is connected. Instead the driver (which holds the connection) asks
    # the engine to write a PNG each turn; stream.py --from-file just serves that
    # file. Cheap and contention-free. Enabled with --screenshot.
    if getattr(args, "screenshot", False):
        try:
            # screenshot is a CMD-level request ({"cmd":"screenshot"}), not an
            # act action type - send it via request(), not act().
            exult.request({"cmd": "screenshot"})
        except Exception:
            pass
    # Advance a PERSISTENT, monotonic turn counter (kb.turn_counter) that
    # survives restarts, so the action log's turn numbers always INCREASE across
    # runs (the per-process 'step' resets to 0 each launch, which made log turns
    # jump backwards after a relaunch). record_action/record_move tag entries
    # with this counter.
    kb.turn_counter = getattr(kb, "turn_counter", 0) + 1
    kb.current_turn = kb.turn_counter
    if "hour" in state:
        _undone = kb.note_clock(((state.get("day") or 0) * 24 + state["hour"]) * 60
                                + int(state.get("minute") or 0))
        if _undone:
            print(f"[{step:03d}] {_undone}", flush=True)
    # Fog-of-war: mark the avatar's current cell explored (for the map tool).
    _pp0 = state.get("player") or {}
    if _pp0.get("tx") is not None:
        kb.record_visit(_pp0["tx"], _pp0["ty"],
                        region=str(state.get("map_num", "world")))
        # The way just walked, if it was walked (not a moongate or a boat).
        _at = (_pp0["tx"], _pp0["ty"])
        _was = session.get("trail_at")
        if (_was and session.get("last_action_type") in ("goto", "move", "explore")
                and session.get("trail_map") == state.get("map_num", 0)):
            kb.record_trail(_was, _at)
        session["trail_at"], session["trail_map"] = _at, state.get("map_num", 0)
        # A ladder takes you elsewhere at once: remember where.
        _up = session.pop("climbed", None)
        if _up and (abs((_pp0.get("tz") or 0) - _up[2]) >= 5
                    or max(abs(_at[0] - _up[0]), abs(_at[1] - _up[1])) > 12):
            kb.stairs_to[f"{_up[3]},{_up[4]}"] = [*_at, _pp0.get("tz") or 0]
        kb.party = {m.get("name") for m in state.get("party_members") or []}
        if not state.get("conversation_in_progress"):
            _arr = kb.arrive_in(*_at)
            if _arr:
                print(f"[{step:03d}] came to {_arr}")
        # Building directory: rescan every few turns or after moving on.
        _last = session.get("bscan_at")
        if (_last is None or step - session.get("bscan_step", -99) >= 4
                or max(abs(_pp0["tx"] - _last[0]), abs(_pp0["ty"] - _last[1])) > 12):
            try:
                _bs = exult.request({"cmd": "buildings", "radius": 40})
                if isinstance(_bs, dict) and _bs.get("ok"):
                    kb.update_buildings(_bs.get("buildings") or [], kb.turn_counter)
                    session["bscan_at"] = (_pp0["tx"], _pp0["ty"])
                    session["bscan_step"] = step
            except Exception:
                pass
        _abs_people = [{"name": n.get("name"),
                        "tx": n.get("tx", _pp0["tx"] + n.get("dx", 0)),
                        "ty": n.get("ty", _pp0["ty"] + n.get("dy", 0))}
                       for n in (state.get("nearby") or []) if not n.get("dead")]
        kb.note_building_presence(_pp0["tx"], _pp0["ty"], bool(state.get("indoors")),
                                  _abs_people, state.get("hour"))
    # Stat-change logging: notice hp/food/gold changes turn-to-turn and record
    # them in the action log so the stateless agent KNOWS an event happened
    # (took damage, got hungry, gained/spent money) rather than only seeing the
    # new number in isolation.
    _prev_stats = session.get("prev_stats") or {}
    for _k, _label, _dir in (("hp", "HP", "dmg"), ("food", "food", "hunger"),
                             ("gold", "gold", "gold")):
        _cur = _pp0.get(_k)
        _old = _prev_stats.get(_k)
        if isinstance(_cur, int) and isinstance(_old, int) and _cur != _old:
            _delta = _cur - _old
            if _k == "gold":
                kb.record_action(f"gold {'+' if _delta>0 else ''}{_delta} (now {_cur})")
            elif _delta < 0:  # hp/food dropping is the notable event
                _why = "took damage" if _k == "hp" else "got hungrier"
                kb.record_action(f"{_label} {_old}->{_cur} ({_why})")
            elif _k == "hp" and _delta > 0:
                kb.record_action(f"HP {_old}->{_cur} (healed)")
    session["prev_stats"] = {"hp": _pp0.get("hp"), "food": _pp0.get("food"),
                             "gold": _pp0.get("gold")}
    if window.available:
        window.update_turn(kb.turn_counter)   # persistent monotonic turn, not per-run step
        window.set_dialog(format_dialog(state))
        # Zork-style room description for the Room panel (guarded: tkinter window
        # may not implement set_room).
        if hasattr(window, "set_room"):
            try:
                _objs = state.get("objects") or []
                _nb = state.get("nearby") or []
                window.set_room(describe_room(state, _recognize_place(_objs, _nb, state)))
            except Exception:
                pass
        # Inspector panels: quests, NPC knowledge, and stats.
        try:
            nearby_names = [n.get("name") for n in (state.get("nearby") or []) if n.get("name")]
            window.set_quests(kb.quests_pretty())
            if hasattr(window, "set_quests_data"):
                try:
                    window.set_quests_data(kb.quest_view(max_open=30))
                except Exception:
                    pass
            window.set_resolved_quests(kb.resolved_quests_list())
            window.set_npc_tree(kb.npcs_tree_data())
            window.set_topics_tree(kb.topics_tree_data())
            # Aggregated notes/journal for a dedicated panel (the notes were
            # only visible buried in the NPC tree before). Guarded: the tkinter
            # window may not implement set_notes.
            if hasattr(window, "set_notes"):
                try:
                    window.set_notes(kb.npc_notes_view(limit_npcs=30, notes_each=8))
                    if hasattr(window, "set_plan"):
                        window.set_plan(kb.plan_line())
                except Exception:
                    pass
            window.set_plot(kb.episodic_summary or "(no plot summary yet - the LLM builds this)")
            p = state.get("player") or {}
            # Feed the Show-inventory button from the always-on player state
            # (no extra engine query, no agent turn spent).
            try:
                _worn = p.get("worn") or {}
                _carry = p.get("carrying") or []
                _inv = "WORN:\n" + ("\n".join(f"  {slot}: {item}"
                                              for slot, item in _worn.items())
                                    if _worn else "  (nothing worn)")
                _inv += "\n\nCARRYING (" + str(len(_carry)) + "):\n" + (
                    "\n".join(f"  - {c}" for c in _carry) if _carry
                    else "  (pack empty)")
                window.set_inventory(_inv)
            except Exception:
                pass
            if hasattr(window, "set_party_sheets"):
                try:
                    _pages = _party_sheets(state)
                    window.set_party_sheets(_pages)
                    if not _pages:
                        print("[inspector] the game sent no party pages", flush=True)
                except Exception as _e:
                    print(f"[inspector] party tabs failed: {_e!r}", flush=True)
            # Always-visible game status line.
            window.set_gstatus(
                f"{state.get('time_of_day','?')} (h{state.get('hour','?')})  "
                f"pos({p.get('tx')},{p.get('ty')},z{p.get('tz',0)})  hp {p.get('hp')}/{p.get('max_hp')}  gold {p.get('gold')}  food {p.get('food')}  "
                f"str {p.get('str')} dex {p.get('dex')} int {p.get('int')}  "
                f"{'IN COMBAT' if state.get('in_combat') else ''}")
            # Keep the GUI's "Show map" button supplied with a fresh area map
            # each turn (this is for the OPERATOR; it does NOT go into the LLM
            # context - that only happens when the LLM calls the map tool).
            try:
                window.set_area_map(kb.render_area_map(
                    p.get("tx", 0), p.get("ty", 0),
                    region=str(state.get("map_num", "world"))))
            except Exception:
                pass
            # Structured stats: labelled key/value pairs for distinct boxes.
            _resolved = sum(1 for q in kb.quests.values() if q.get("status") == "done")
            _ts = kb.tool_stats or {}
            # Health, gold and the like are on the party tabs.
            stats_kv = {
                "NPCs met": len(kb.npcs),
                "Places": len(kb.places),
                "Topics": len(kb.topics),
                "Quests": len(kb.quests),
                "Quests resolved": _resolved,
                "Dialogue mem": len(kb.dialogue_history),
                "Actions mem": len(kb.action_history),
                "Hints": len(kb.hints),
                "Ways walked": len(kb.trail["edges"]),
                "Searched empty": len(kb.searched_empty),
                "Plot summary (chars)": len(kb.episodic_summary),
                "Turns": _ts.get("turns", 0),
                "Parse fails": _ts.get("parse_fail", 0),
            }
            window.set_stats_kv(stats_kv)
            window.set_tool_stats(kb.tool_stats_pretty(top=20))
            if hasattr(window, "set_guard_stats"):
                try:
                    window.set_guard_stats(kb.guard_stats_data(top=30))
                except Exception:
                    pass
            if hasattr(window, "set_action_digest"):
                try:
                    window.set_action_digest("\n".join(kb.action_view(60)))
                except Exception:
                    pass
        except Exception:
            pass

    # NOTE: no auto-feed / survival net. Identifying food in the inventory
    # (apple, mutton, bread...) and eating BEFORE starving is exactly the kind of
    # general reasoning the agent should do itself - "use" a food item from the
    # pack. We surface food + hunger clearly (always-on inventory, food level,
    # and a low-food warning) and let the LLM own the decision.

    if not state.get("world_loaded"):
        if window.available:
            window.set_thinking("World not loaded yet; waiting...")
        time.sleep(args.delay)
        return

    # Remember where nearby NPCs are, so quests involving them can be navigated
    # to later even after we walk away.
    _p = state.get("player") or {}
    _ptx, _pty = _p.get("tx", 0), _p.get("ty", 0)
    # Record a persistent "home base" (starting area) the very first loaded turn
    # so the agent can always navigate back even after wandering far.
    if not kb.place_pos("start area"):
        kb.record_place("start area", _ptx, _pty, kind="home",
                        note="where you began; a safe town to return to")
    for _n in (state.get("nearby") or []):
        if _n.get("name") and not _n.get("dead"):
            kb.see_npc(_n["name"], _ptx + _n.get("dx", 0), _pty + _n.get("dy", 0))
    # Build the mental map: record only genuine NAVIGATION landmarks a human
    # would note (buildings/purpose, gates, signs, stairs, wells, bridges) - not
    # furniture/clutter (bed, chest, door, inkwell) which added noise without
    # helping navigation. Purpose-y words get a "building" kind so the agent can
    # reason about where things are (e.g. an inn/smithy/temple).
    _BUILDING_WORDS = ("inn", "tavern", "shop", "temple", "smithy", "forge",
                       "stables", "church", "shrine", "guild", "bank", "market")
    _LANDMARK_WORDS = ("sign", "gate", "gateway", "stairs", "ladder", "bridge",
                       "well", "fountain", "statue", "fortress")
    for _o in (state.get("objects") or []):
        nm = (_o.get("name") or "").lower()
        if any(w in nm for w in _BUILDING_WORDS):
            kb.record_place(_o["name"], _ptx + _o.get("dx", 0),
                            _pty + _o.get("dy", 0), kind="building")
        elif any(w in nm for w in _LANDMARK_WORDS):
            kb.record_place(_o["name"], _ptx + _o.get("dx", 0),
                            _pty + _o.get("dy", 0), kind="landmark")

    # FUNCTIONAL BUILDING INFERENCE: many buildings are not labeled with their
    # purpose - a human recognizes a stable by its horses/trough/hay, a smithy
    # by its anvil/forge/bellows, etc. Detect characteristic contents in view
    # and record the building as a navigable landmark so the agent can "goto
    # stables" instead of wandering. Keyed on distinctive item sets.
    _FUNCTION_MARKERS = {
        "stables": ("water trough", "horseshoe", "hay", "haystack", "trough",
                    "stall", "saddle", "pitchfork", "manger"),
        "smithy": ("anvil", "forge", "bellows", "tongs"),
        "kitchen": ("oven", "hearth", "cauldron", "cooking"),
    }
    # What a stable has that a smithy doesn't. A horseshoe (plus tongs) is a
    # smithy; "horse" used to substring-match "horseshoe" and count as a live
    # horse, which put the "stables" landmark inside the blacksmith's hut.
    _STABLE_CORE = {"water trough", "hay", "haystack", "trough", "stall",
                    "saddle", "manger"}

    def _marker_of(_name, _markers):
        _low = (_name or "").lower()
        _words = set(re.findall(r"[a-z]+", _low))
        for _m in _markers:      # whole words only ("horseshoe" is not "horse")
            if (_m in _low) if " " in _m else (_m in _words):
                return _m
        return None

    _people = state.get("nearby") or []
    for _bld, _markers in _FUNCTION_MARKERS.items():
        _hits = [_o for _o in (state.get("objects") or [])
                 if _marker_of(_o.get("name"), _markers)]
        _distinct = {_marker_of(_o.get("name"), _markers) for _o in _hits}
        if _bld == "stables":
            # A horse standing close by is itself a marker - but it needs the
            # building's own furniture too (a horse can be led anywhere).
            if any("horse" in re.findall(r"[a-z]+", (n.get("name") or "").lower())
                   and abs(n.get("dx", 99)) + abs(n.get("dy", 99)) <= 10
                   for n in _people):
                _distinct.add("horse")
            _ok_bld = (bool(_hits) and len(_distinct) >= 2
                       and bool(_distinct & (_STABLE_CORE | {"horse"})))
        else:
            _ok_bld = len(_distinct) >= 2
        if _ok_bld:
            # Center the landmark on the marker cluster (average offset).
            _dx = sum(_o.get("dx", 0) for _o in _hits) // max(1, len(_hits))
            _dy = sum(_o.get("dy", 0) for _o in _hits) // max(1, len(_hits))
            kb.record_place(_bld, _ptx + _dx, _pty + _dy, kind="building",
                            note=f"recognized by its {', '.join(sorted(_distinct))}")

    # Persist notable OBSERVATIONS (deduped): ambient speech overheard, plus
    # notable objects seen (bodies, chests, keys, etc). This gives the agent a
    # durable record of "things I saw / heard" beyond the current frame.
    for _a in (state.get("ambient_speech") or []):
        _said = (_a.get("said") or "").strip()
        if _said:
            _who = _a.get("who") or "someone"
            if kb.note_overheard(_who, _said):
                print(f"[{step:03d}] overheard {_who}: {_said}")
    for _o in (state.get("objects") or []):
        _onm = _o.get("name") or ""
        _is_container = _o.get("container") or _o.get("body")
        if _is_container or kb.is_notable_object(_onm):
            _ox, _oy = _ptx + _o.get("dx", 0), _pty + _o.get("dy", 0)
            # Record it as a goto-able PLACE so the agent can RETURN to it
            # later ("goto chest", "goto parrot") instead of losing its location
            # when it scrolls off the per-turn "objects nearby" list. This turns
            # ephemeral sightings into durable, navigable memory. Skip ultra-
            # common furniture that would clutter the map.
            _low = _onm.lower()
            _skip = any(w in _low for w in ("wall", "floor", "roof", "window",
                                            "fence", "post", "garbage", "tree",
                                            "table", "chair", "light source"))
            if _onm and not _skip:
                kb.record_place(_onm, _ox, _oy,
                                kind=("container" if _is_container else "seen"))

    # Record NPC dialog into the journal + dialogue history (with speaker).
    npc_text = state.get("npc_text")
    if state.get("conversation_in_progress") and npc_text:
        cur_npc = session.get("current_npc", "?")
        # Speaker attribution rule: we ONLY trust a speaker that was set
        # deliberately - when the agent issued a `talk` action (current_npc set
        # to that NPC) or a name was revealed mid-conversation. If a conversation
        # somehow produced NPC text without a known partner, we do NOT guess by
        # proximity: guessing is exactly what misfiled companion dialogue under a
        # nearby "dog". Per policy, unknown attribution defaults to a clearly
        # labelled "unknown speaker" so nothing is ever blamed on the wrong
        # character. (Better a truthful "unknown" than a confident wrong guess.)
        # The engine knows whose face is up. People walk up and start talking by
        # themselves: the whole scene of Feridwyn accusing Tobias, and Camille
        # begging us to clear him, was filed under "unknown speaker" and lost.
        _speaker = state.get("speaker")
        if cur_npc in ("?", "", None, "unknown speaker"):
            cur_npc = _speaker or "unknown speaker"
            session["current_npc"] = cur_npc
        # NAME REVEAL: NPCs are shown by a generic role ("shopkeeper", "peasant",
        # "guard") until they tell you their name. When a line reveals "My name
        # is X", merge the generic-role record into the real name so we don't
        # split one NPC across two records (e.g. shopkeeper -> Apollonia).
        import re as _re
        _mn = _re.search(r"[Mm]y name is ([A-Z][A-Za-z'\-]+)", npc_text or "")
        if _mn:
            _real = _mn.group(1)
            _generic_roles = ("shopkeeper", "peasant", "guard", "man", "woman",
                              "noble", "fighter", "sage", "merchant", "beggar",
                              "child", "sailor", "monk", "healer", "innkeeper",
                              "unknown speaker")
            if cur_npc.lower() in _generic_roles and _real != cur_npc:
                kb.merge_npc(cur_npc, _real)
                cur_npc = _real
                session["current_npc"] = _real
                print(f"[{step:03d}] name reveal: merged '{_mn.group(0)}' -> {_real}")
        # A companion may speak up in somebody else's talk: their line is theirs,
        # the topics offered stay with the person being talked to.
        kb.record_npc_line(_speaker or cur_npc, npc_text,
                           during=cur_npc if _companion_speaking(state, cur_npc) else None)
        # Capture the answer TOPICS offered now (the dialogue-tree branches) so
        # the agent has a persistent record of what it can still ask this NPC.
        if state.get("answers"):
            kb.record_npc_choices(cur_npc, state.get("answers"))
        if npc_text != session.get("last_captured_line"):
            session["last_captured_line"] = npc_text
            # (What they say is in their record, word for word; notes on people
            # are the agent's own.)
            # Cross-cutting TOPIC capture: file this line under the subject the
            # agent last asked about (the chosen dialogue topic), so knowledge
            # about themes like "the Fellowship" aggregates across every NPC.
            # NOTE: topics are now authored solely by the LLM (via the add_topic
            # tool) so the topic list reflects its own evolving understanding -
            # we no longer auto-file verbatim dialogue into topics here.
    if not state.get("conversation_in_progress"):
        session.pop("current_topic", None)
        # The talk is over, so the next words are not this person's unless we
        # talk to them again: a bed's "In how many hours shall we wake thee
        # up?" was filed under the blacksmith, with his topics listed below it.
        session["current_npc"] = "?"

    _orig_action, _orig_reason = None, None   # set once the model replies
    # --no-guards: nothing below may replace what the model chose. Only steps
    # that carry out its own choice (names -> tiles, pages of speech) still run.
    _ng = bool(getattr(args, "no_guards", False))
    if args.dry_run:
        reason, action = scripted_reply(step, state)
    else:
        # OPERATOR SAVE: if the GUI Save-game button was pressed, save the game
        # now (the driver owns the engine socket) and ack back to the GUI.
        if window.available and window.consume_save_request():
            try:
                _sr = exult.act({"type": "save"})
                _ok = bool(isinstance(_sr, dict) and _sr.get("ok"))
                print(f"[{step:03d}] operator SAVE -> {_sr}")
                window.set_save_ack(_ok)
            except Exception as _e:
                print(f"[{step:03d}] operator SAVE failed: {_e}")
                window.set_save_ack(False)
            return   # saving is a non-game side-effect; don't advance this cycle
        # OPERATOR INTERVIEW: if the human asked the agent a question, answer it
        # out-of-band using the CURRENT game context - WITHOUT advancing the game
        # or altering the agent's memory. This lets us probe its reasoning
        # ("why are you carrying a pitchfork?") separately from play.
        _ask = window.get_ask() if window.available else None
        _ask_from = "operator"
        if not _ask:
            # File hooks the external Twitch bridge writes to:
            #  - ask_queue.txt : one QUESTION per line (viewers via !ask). We pop
            #    the FIRST line each turn (FIFO) so many viewers can queue up.
            #  - ask.txt       : single-shot (legacy / scripted).
            _dir = os.path.dirname(os.path.abspath(__file__))
            try:
                qf = os.path.join(_dir, "ask_queue.txt")
                if os.path.isfile(qf):
                    _lines = [l for l in open(qf, encoding="utf-8").read().splitlines() if l.strip()]
                    if _lines:
                        _ask = _lines[0].strip()
                        _ask_from = "twitch"
                        open(qf, "w", encoding="utf-8").write("\n".join(_lines[1:]))
            except OSError:
                pass
            if not _ask:
                try:
                    af = os.path.join(_dir, "ask.txt")
                    if os.path.isfile(af):
                        _q = open(af, encoding="utf-8").read().strip()
                        if _q:
                            _ask = _q
                            open(af, "w", encoding="utf-8").close()
                except OSError:
                    pass
        if _ask:
            try:
                # Compact, PROSE-friendly context (not the full state JSON, which
                # the model echoed). Give it what it needs to explain itself.
                _pp = state.get("player") or {}
                _recent = kb.action_view(12) if kb else []
                _cur_q = kb.current_quest if kb else None
                _ctx = (
                    "Plot so far: " + (kb.episodic_summary or "(none yet)") + "\n"
                    "Current focus quest: " + str(_cur_q) + "\n"
                    "Position: " + f"({_pp.get('tx')},{_pp.get('ty')}) elevation {_pp.get('tz',0)}" + "\n"
                    "Wearing: " + str(_pp.get("worn") or {}) + "\n"
                    "Carrying: " + str(_pp.get("carrying") or []) + "\n"
                    "Recent actions:\n  " + "\n  ".join(str(a) for a in _recent))
                _iprompt = (
                    "You are the character/agent playing Ultima VII. A viewer sent "
                    "you a MESSAGE. Do TWO things:\n"
                    "1) ANSWER in plain English (under 3 sentences, honest and "
                    "specific, first person). If unsure or mistaken, say so.\n"
                    "2) Decide if the message is GUIDANCE to act on in gameplay "
                    "vs. just a question.\n"
                    "Reply EXACTLY as:\nANSWER: <reply>\nACTIONABLE: <yes|no>\n\n"
                    "=== YOUR SITUATION ===\n" + _ctx +
                    "\n\n=== THEIR MESSAGE ===\n" + _ask + "\n")
                _iprompt = (
                    "You are the character/agent playing Ultima VII. A viewer sent "
                    "you a MESSAGE. Do TWO things:\n"
                    "1) ANSWER in plain English (under 3 sentences, honest, first "
                    "person). If unsure or mistaken, say so.\n"
                    "2) CLASSIFY the message as exactly one of:\n"
                    "   EPHEMERAL - just a question about your thoughts; change "
                    "nothing.\n"
                    "   HINT - a short-term tip to act on soon (e.g. 'try the "
                    "north door'); you'll keep it in mind for a few turns.\n"
                    "   QUEST - a NEW lasting goal or major direction (e.g. 'your "
                    "real objective is to find Batlin in Britain'); worth adding "
                    "to your quest log permanently.\n"
                    "Reply EXACTLY as:\nANSWER: <reply>\nKIND: <EPHEMERAL|HINT|QUEST>"
                    "\nTITLE: <if QUEST, a short quest title; else ->>\n\n"
                    "=== YOUR SITUATION ===\n" + _ctx +
                    "\n\n=== THEIR MESSAGE ===\n" + _ask + "\n")
                _ans = ollama.chat_ex("You are a game-playing agent explaining "
                                      "your reasoning in plain English.",
                                      _iprompt, force_json=False)
                _raw = (_ans.get("content") or "").strip() if isinstance(_ans, dict) else str(_ans)
                # Parse ANSWER / KIND / TITLE (fall back to whole text as answer).
                _atext = _raw
                _kind = "EPHEMERAL"
                _qtitle = ""
                import re as _re
                _ma = _re.search(r"ANSWER:\s*(.+?)(?:\nKIND:|$)", _raw, _re.S | _re.I)
                if _ma:
                    _atext = _ma.group(1).strip()
                _mk = _re.search(r"KIND:\s*(EPHEMERAL|HINT|QUEST)", _raw, _re.I)
                if _mk:
                    _kind = _mk.group(1).upper()
                _mt = _re.search(r"TITLE:\s*(.+)", _raw, _re.I)
                if _mt:
                    _qtitle = _mt.group(1).strip().strip("->").strip()
                print(f"[{step:03d}] MESSAGE: {_ask}\n         A: {_atext[:200]}"
                      f"  [kind={_kind}{(' title='+_qtitle) if _qtitle else ''}]")
                # Route the answer to the ORIGINATING channel only, keeping the
                # operator's private GUI chat separate from public Twitch chat.
                # Only tag the answer when something actually CHANGED (a hint
                # noted or a quest added). A pure question needs no tag.
                _tag = {"HINT": "[noted as a HINT - I'll act on it soon]",
                        "QUEST": f"[added a QUEST: {_qtitle or _ask[:40]}]"}.get(_kind, "")
                _shown = (_atext or "(no answer)") + ("\n" + _tag if _tag else "")
                if _ask_from == "operator":
                    if window.available:
                        window.set_answer(_shown)
                # Persist based on the agent's OWN classification:
                #  EPHEMERAL -> nothing stored (pure interview).
                #  HINT      -> active hint for a few turns (transient steering).
                #  QUEST     -> a durable new quest in the log (long-term goal).
                if _kind == "HINT":
                    session["hint"] = _ask
                    session["hint_ttl"] = 3
                    kb.record_hint(_ask, step)
                    print(f"[{step:03d}] (message -> transient HINT)")
                elif _kind == "QUEST":
                    _title = _qtitle or _ask[:60]
                    kb.add_quest(title=_title, priority=2,
                                 notes=f"From operator/viewer message: {_ask}")
                    kb.record_hint(_ask, step)   # also note it as guidance
                    print(f"[{step:03d}] (message -> new QUEST: {_title})")
                # For TWITCH-sourced messages only, write the Q&A to a file so the
                # Twitch bridge can post it back to chat + OBS. Operator/GUI chat
                # stays private and is NOT written here.
                if _ask_from == "twitch":
                    try:
                        _dir = os.path.dirname(os.path.abspath(__file__))
                        with open(os.path.join(_dir, "agent_answer.txt"), "w",
                                  encoding="utf-8") as _af:
                            _af.write(f"Q: {_ask}\nA: {_shown}")
                    except OSError:
                        pass
            except Exception as _e:
                _fail = f"(interview failed: {_e})"
                if _ask_from == "operator" and window.available:
                    window.set_answer(_fail)
                elif _ask_from == "twitch":
                    try:
                        _dir = os.path.dirname(os.path.abspath(__file__))
                        open(os.path.join(_dir, "agent_answer.txt"), "w",
                             encoding="utf-8").write(f"Q: {_ask}\nA: {_fail}")
                    except OSError:
                        pass
            return   # interview iteration: do NOT advance the game this cycle
        # Pull any user hint typed into the GUI; keep it active for a few turns
        # AND record it permanently so the agent can recall it later.
        h = None
        if window.available:
            h = window.get_hint()
        # Also accept a hint dropped into a file (hint.txt next to the driver),
        # so hints can be sent without the GUI (scriptable). The file is
        # consumed (emptied) once read.
        if not h:
            try:
                hf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hint.txt")
                if os.path.isfile(hf):
                    txt = open(hf, encoding="utf-8").read().strip()
                    if txt:
                        h = txt
                        open(hf, "w", encoding="utf-8").close()  # consume it
            except OSError:
                pass
        if h:
            session["hint"] = h
            session["hint_ttl"] = 3
            kb.record_hint(h, step)
            print(f"[{step:03d}] USER HINT: {h}")
        alert_parts = []
        _rn = session.pop("review_nudge", None)
        if _rn and _ADVICE:
            alert_parts.append(_rn)
        if session.get("hint") and session.get("hint_ttl", 0) > 0:
            alert_parts.append("Message from the operator: " + session["hint"])
            session["hint_ttl"] -= 1
            if session["hint_ttl"] <= 0:
                session.pop("hint", None)
        # One-shot: shown on the turn after it was set, then gone.
        if session.get("last_bump"):
            alert_parts.append(session.pop("last_bump"))
        # Periodically remind the agent to refresh its running plot summary so
        # 'story_so_far' stays current (it's the always-in-context memory; detail
        # is in recall/quests tools). Every ~15 turns.
        if _ADVICE and step > 0 and step % 15 == 0:
            alert_parts.append(
                "Update your running plot summary now: include a \"plot_summary\" "
                "field (<=1000 chars) capturing the overall story so far - who/what "
                "matters, key clues, and your current objective. Leave out where "
                "you are standing right now and whether you are stuck (that goes "
                "stale).")
        # Contradiction check (any turn, cheap): if the plot summary still frames
        # a body/search as a goal but we've already searched bodies empty, flag
        # it so the LLM rewrites its OWN narrative (we never edit its prose).
        _summ_low = (kb.episodic_summary or "").lower()
        if (_ADVICE and kb.searched_empty and "body" in _summ_low
                and ("search" in _summ_low or "unsearched" in _summ_low
                     or "evidence" in _summ_low)):
            alert_parts.append(
                "NOTE: your plot summary still treats searching a body as a goal, "
                "but already_searched_empty shows you already emptied it (nothing "
                "there). Rewrite \"plot_summary\" to drop that dead lead and set a "
                "real next objective (a person to ask, a place to explore).")
        alert = "  ".join(alert_parts)
        # --- Context budget feedback loop -------------------------------
        # Decide how hard to squeeze the raw context tiers based on LAST turn's
        # measured prompt size relative to num_ctx. As the playthrough grows and
        # the prompt creeps toward the limit, shrink the verbose windows and
        # fold the dialogue that scrolls off into the durable episodic summary,
        # so clues survive compression instead of being dropped.
        ctx_max = session.get("ctx_max") or ollama.num_ctx or 8192
        last_pt = session.get("last_prompt_tokens", 0)
        # Reserve headroom for the RESPONSE: if prompt+response would exceed
        # num_ctx, Ollama returns an EMPTY reply (the observed 90-96% -> ''
        # parse failures). Budget the prompt against a usable ceiling that
        # leaves room to generate, and squeeze hard well before the real limit.
        reserve = 500  # tokens kept free for the model's answer
        usable = max(1, ctx_max - reserve)
        frac = last_pt / usable
        # Dynamic sizing: pick the level that keeps the prompt near a target
        # band. Below the band we EXPAND short-term memory (negative levels) to
        # use the spare context; above it we shrink. This fills the available
        # window instead of leaving it idle at ~55%.
        if frac >= 0.85:
            squeeze = 3
        elif frac >= 0.72:
            squeeze = 2
        elif frac >= 0.60:
            squeeze = 1
        elif frac >= 0.45:
            squeeze = 0
        elif frac >= 0.30:
            squeeze = -1    # expand: plenty of room
        else:
            squeeze = -2    # expand a lot: lots of idle context
        # Damp the controller: move at most ONE level per turn toward the
        # target so a big expansion doesn't overshoot and cause oscillation.
        _prev = session.get("squeeze", 0)
        if squeeze > _prev + 1:
            squeeze = _prev + 1
        elif squeeze < _prev - 1:
            squeeze = _prev - 1
        session["squeeze"] = squeeze
        # When under pressure, compress old dialogue into story_so_far and drop
        # it from the raw window (keep the most recent exchanges intact).
        if squeeze >= 2:
            keep = 8 if squeeze == 2 else 4
            folded = kb.fold_dialogue_into_summary(keep_recent=keep)
            if folded:
                print(f"[{step:03d}] context {int(100*last_pt/ctx_max)}%: folded {folded} old "
                      f"dialogue lines into story_so_far (squeeze={squeeze})")
        # If the agent just used "recall", surface that character's saved
        # dialogue tree in THIS turn's state (one-shot, then cleared).
        _recalled = session.pop("recalled", None)
        if _recalled is not None:
            state["recalled"] = _recalled
        _qd = session.pop("quest_detail", None)
        if _qd is not None:
            state["quest_detail"] = _qd
        _am = session.pop("area_map", None)
        if _am is not None:
            state["area_map"] = _am
        _lm = session.pop("local_map", None)
        if _lm is not None:
            state["local_map"] = _lm
        _ex = session.pop("examined", None)
        if _ex is not None:
            state["examined"] = _ex
        # Time/progress awareness: give the model the turn number and how many
        # recent turns it has pursued the SAME goal, so it can notice it is
        # stuck in a cycle and change tack (self-sufficiency, not steering).
        state["turn"] = step
        # Did-not-move signal: if the LAST action was a move/goto but our
        # position is unchanged, the move was blocked/failed. The LLM often
        # doesn't notice this on its own, so flag it EXPLICITLY.
        _cur_xy = ((state.get("player") or {}).get("tx"),
                   (state.get("player") or {}).get("ty"))
        _last_at = session.get("last_action_type")
        if (_last_at in ("move", "goto")
                and _cur_xy == session.get("xy_before_last_action")
                and _cur_xy[0] is not None):
            state["last_move_failed"] = True
        session["xy_before_last_action"] = _cur_xy
        _hist = session.get("reason_hist", [])
        if _hist:
            _head = " ".join(_hist[-1].split()[:3])
            state["same_goal_streak"] = sum(
                1 for r in _hist if " ".join(r.split()[:3]) == _head)
        # Position-based stuck signal (robust to varied reasoning text and
        # interleaved guard turns): if the last ~10 turns barely moved, tell the
        # model plainly. This catches "standing in one spot re-trying variations"
        # that the goal-head streak misses.
        _ph = session.setdefault("stuck_pos_x", [])
        _ph2 = session.setdefault("stuck_pos_y", [])
        _gain_key = (len(kb.npcs), len(kb.quests), len(getattr(kb, "leads", []) or []),
                     len((state.get("player") or {}).get("carrying") or []),
                     sum((r or {}).get("times_talked", 0) for r in kb.npcs.values()))
        if _gain_key != session.get("gain_key"):
            # Something was gained here (an item, a lead, a talk): working one
            # spot is not being stuck. Start the still-standing window over.
            session["gain_key"] = _gain_key
            del _ph[:]
            del _ph2[:]
        if not state.get("conversation_in_progress"):
            # Talking IS standing still; it used to trip "NOT MOVED ~10 turns".
            _ph.append((state.get("player") or {}).get("tx"))
            _ph2.append((state.get("player") or {}).get("ty"))
        del _ph[:-10]
        del _ph2[:-10]
        _recent_tiles = set(zip(_ph, _ph2))
        # STUCK if barely moving (<=2 distinct tiles) OR confined to a SMALL
        # bounding box for many turns - the latter catches a two-spot ping-pong
        # (e.g. bouncing between the victim tile and the stables-entrance tile ~9
        # apart), which slips past the distinct-tiles test but is still a loop.
        _xs = [x for x in _ph if x is not None]
        _ys = [y for y in _ph2 if y is not None]
        _bbox_small = (len(_xs) >= 8
                       and (max(_xs) - min(_xs)) <= 12
                       and (max(_ys) - min(_ys)) <= 12)
        if len(_ph) >= 8 and (len(_recent_tiles) <= 2 or _bbox_small):
            state["stuck_in_place"] = True
        # Turns-since-real-progress: a stronger "you're wasting time" signal than
        # a raw turn count. Progress = a quest resolved or a NEW npc met. If many
        # turns pass with NO progress, surface it so the agent gives up on what
        # isn't working (it tends to loop without a sense of futility).
        _prog_key = (sum(1 for q in kb.quests.values() if q.get("status") == "done"),
                     session.get("gain_key"))
        if state.get("conversation_in_progress"):
            # A conversation is progress in the making, not a stall: hold the
            # clock (it read 35 "turns without progress" after the Mayor's
            # whole briefing).
            session["last_progress_turn"] = session.get("last_progress_turn", step) + 1
        if _prog_key != session.get("last_progress_key"):
            session["last_progress_key"] = _prog_key
            session["last_progress_turn"] = step
            session["last_deprio_turn"] = step   # reset the decay clock on progress
        state["turns_since_progress"] = step - session.get("last_progress_turn", step)
        # Quest-priority DECAY: if the agent keeps pursuing the same goal with NO
        # progress, the quest it's effectively 'on' (matched by its recent goal
        # text) gets its priority lowered so it naturally moves to other quests.
        # It's stateless and owns its quest log, so we don't delete - we let
        # futility decay priority. Trigger on EITHER a long no-progress stall OR
        # a tight physical loop (confined to a small area many turns), since
        # trivial quest auto-resolves can keep resetting the no-progress timer
        # while the avatar is really stuck (e.g. the fortress descend churn).
        _confined = (state.get("stuck_in_place")
                     or (session.get("wedge_recent") and len(session["wedge_recent"]) >= 6
                         and (max(t[0] for t in session["wedge_recent"])
                              - min(t[0] for t in session["wedge_recent"])) <= 6
                         and (max(t[1] for t in session["wedge_recent"])
                              - min(t[1] for t in session["wedge_recent"])) <= 6))
        _stalled = state["turns_since_progress"] >= 40
        if (_ADVICE and (_stalled or _confined)
                and step - session.get("last_deprio_turn", -999) >= 25):
            session["last_deprio_turn"] = step
            _recent_goal = " ".join((session.get("reason_hist") or [])[-3:])
            demoted = kb.deprioritize_matching_quest(_recent_goal)
            if demoted:
                print(f"[{step:03d}] quest-decay: lowered priority of '{demoted}' "
                      f"(stalled/confined loop)")
                session["last_bump"] = (
                    f"You've spent many turns on '{demoted}' with no progress, so "
                    "its priority was lowered. Work a DIFFERENT quest now - check "
                    "your quest log and pick another high-priority one, and LEAVE "
                    "this area to pursue it.")
        # Tell summarize_state who we're talking to, so it can proactively show
        # which topics we've already asked this NPC and which we have NOT.
        if state.get("conversation_in_progress"):
            state["_convo_npc"] = session.get("current_npc")
        # Operator-adjustable temporal-memory window (GUI 'Turn memory' box).
        if window.available:
            state["_turn_window_override"] = window.get_turn_window()
        # Compute the least-explored compass direction (fog of war) so the
        # explore guard can head toward GENUINELY NEW territory - discovering
        # new buildings - instead of shuffling within the already-explored
        # pocket (seen live: it circled the stable pen for dozens of turns).
        try:
            _pp_ex = state.get("player") or {}
            session["explore_bearing"] = kb.unexplored_bearing(
                _pp_ex.get("tx", 0), _pp_ex.get("ty", 0)) if kb else None
        except Exception:
            session["explore_bearing"] = None
        _user = summarize_state(state, kb, session.pop("last_look", ""), alert, squeeze)
        session.pop("heard_unshown", None)     # told now
        session.pop("blows_unshown", None)
        session.pop("music_unshown", None)
        session.pop("teleport_unshown", None)
        session.update(session.pop("_tell", None) or {})
        for _k in ("music_changed", "enemies", "health_changed"):
            if state.get(_k):
                print(f"[{step:03d}] {_k}: " + "; ".join(state[_k]))
        for _b in state.get("fight") or []:
            if "KILLED" in _b or "KNOCKED OUT" in _b:
                kb.record_action(_b)
            print(f"[{step:03d}] fight: {_b}")
        # Operator THROTTLE: wait N ms BEFORE sending the request to ollama, to
        # cool the LLM box when it runs hot (spaces out the GPU-heavy inference
        # calls). Default 0 (no effect); live-adjustable 1-1000 ms via the
        # inspector "throttle ms" control.
        if True:
            try:
                _throttle = (window.get_throttle_ms()
                             if window is not None and hasattr(window, "get_throttle_ms")
                             else getattr(args, "throttle_ms", 0))
                if _throttle and _throttle > 0:
                    time.sleep(min(int(_throttle), 5000) / 1000.0)
            except Exception:
                pass
        _imgs = None
        _mapimg = session.pop("map_image", None)
        if _mapimg:
            _imgs = [_mapimg]
            _user += ("\n\nMAP (attached image): the map you are holding open, "
                      "as it looks in your hands. North is up. Read the place "
                      "names, coastlines and any grid lines or numbers off it "
                      "yourself.")
        elif session.pop("want_screenshot", False):
            _imgs = _capture_screen(exult)
            if _imgs:
                _why = session.pop("auto_shot_why", None)
                _of = session.pop("shot_of", None)
                _user += ("\n\nSCREENSHOT (attached image): the game screen right "
                          "now, " + (f"attached because {_why} - LOOK at it: where "
                                     "are the doors, stairs, streets and buildings?"
                                     if _why else f"for your close look at the {_of}"
                                     if _of else "as you asked") + ". Top-down view "
                          "at an angle, north up; you are the Avatar (blond hair, "
                          "red cape), usually near the middle.")
            else:
                _user += "\n\nSCREENSHOT: the capture failed this time."
        if (state.get("conversation_in_progress") and not state.get("conversation_active")
                and not state.get("number_prompt")
                and not session.get("leaving") and session.get("auto_pages", 0) < 15):
            # The NPC is mid-speech and the only thing to do is turn the page.
            # That was a full model call per page (six for one speech); do it
            # here and give the model the whole speech when its choices appear.
            session["auto_pages"] = session.get("auto_pages", 0) + 1
            print(f"[{step:03d}] listening: speaker={state.get('speaker') or state.get('npc_name')!r} "
                  f"text={(state.get('npc_text') or '')[:120]!r} "
                  f"gump={state.get('gump') or state.get('open_gumps')!r}")
            res = {"content": '{"action":{"type":"continue"},"reason":"(listening)"}',
                   "thinking": "", "prompt_tokens": 0, "response_tokens": 0,
                   "total_tokens": 0}
        else:
            session["auto_pages"] = 0
            session["speech_pages"] = []
            res = ollama.chat_ex(prompt_for_state(state), _user, images=_imgs)
        reply = res["content"]
        reason, action = parse_reply(reply, salvage=not _ng)
        if not reason.startswith("(") and len(reason.strip()) > 2:
            session["own_reason"] = reason
        # --no-guards experiment: snapshot the model's OWN parsed action so we
        # can restore it before dispatch, letting the raw model drive with the
        # guard overrides neutralized (we still keep the essential normalizers:
        # dx/dy->tile, conversation answer-coercion, and the invalid-action
        # safety net - without those the engine simply rejects the action).
        _orig_action = dict(action) if isinstance(action, dict) else action
        _orig_reason = reason
        # SYNTHETIC-CONTINUE translation: if we're in a conversation with NO real
        # answer choices (NPC mid-speech) and the model "picked an option" (it
        # only saw our synthetic "(continue)" option), route that to the real
        # `continue` action. Runs BEFORE guards so it works with --no-guards too.
        # This is the essential normalizer that makes the synthetic option work.
        if (isinstance(action, dict) and action.get("type") == "answer"
                and state.get("conversation_in_progress")
                and not state.get("conversation_active")):
            action = {"type": "continue"}
            reason = "advance the NPC's speech"
            _orig_action = dict(action)   # keep it under --no-guards revert too
            _orig_reason = reason
        # ESSENTIAL NORMALIZER (runs even with --no-guards): resolve a
        # goto/travel BY NAME to coordinates from the agent's KNOWN places / NPC
        # memory when the target isn't currently visible. The engine's goto only
        # knows nearby VISIBLE objects, so `goto {name:"stables"}` fails with
        # "no destination" once off-screen - the model then spams it forever.
        # Filling in tx,ty from our own map makes named travel actually work.
        if (isinstance(action, dict) and action.get("type") == "goto"
                and action.get("name") and action.get("tx") is None and kb is not None):
            _gn = action["name"]
            _vis = {(n.get("name") or "").lower() for n in (state.get("nearby") or [])}
            _vis |= {(o.get("name") or "").lower() for o in (state.get("objects") or [])}
            if _gn.lower() not in _vis:   # not visible -> resolve from memory
                _prec = kb.place_rec(_gn)
                _pos = ([_prec.get("tx"), _prec.get("ty")] if _prec
                        else kb.npc_last_pos(_gn))
                _ppb = state.get("player") or {}
                if _pos and not _prec:
                    # Where they were last, unless they are usually somewhere
                    # else at this hour.
                    _hb = kb.building_for_person(_gn, state.get("hour"))
                    if _hb and not (_hb["x0"] <= _pos[0] <= _hb["x1"]
                                    and _hb["y0"] <= _pos[1] <= _hb["y1"]):
                        _pos = None
                _bid = re.fullmatch(r"\s*[Bb](\d+)\s*", _gn)
                _brec = (kb.buildings.get(f"B{_bid.group(1)}") if _bid
                         else (None if _pos else
                               kb.building_by_sign(_gn) or
                               kb.building_for_person(_gn, state.get("hour"))
                               or kb.building_for_person(_gn)))
                if _brec:
                    # "goto B7", or a person we've seen inside some building.
                    _t = kb.building_target(_brec, _ppb.get("tx", 0), _ppb.get("ty", 0))
                    _prec, _pos = None, [_t[0], _t[1]]
                    reason = f"{reason} [{_brec['id']} {_brec['looks_like']}]"
                _pp = state.get("player") or {}
                _seen_in = _recognize_place(state.get("objects") or [],
                                            state.get("nearby") or [], state).lower()
                if (_prec and _prec.get("tx") is not None and _pp.get("tx") is not None
                        and (max(abs(_prec["tx"] - _pp["tx"]), abs(_prec["ty"] - _pp["ty"]))
                             <= _ARRIVAL_RADIUS
                             or (_seen_in and (_prec.get("name") or "").lower() in _seen_in)
                             or _prec.get("name") == _building_youre_in(state, kb))):
                    # Already INSIDE this place: a goto would just walk to its
                    # centroid and back. Hand it to the redundant-arrival
                    # normalizer below as "arrived", which turns it into a look.
                    session["last_goto_arrived_target"] = str(_gn)
                elif _pos and _pos[0] is not None:
                    action = {"type": "goto", "tx": _pos[0], "ty": _pos[1]}
                    reason = f"{reason} [->({_pos[0]},{_pos[1]})]"
                    _orig_action = dict(action)
                    _orig_reason = reason
        # ESSENTIAL NORMALIZER (runs even with --no-guards): a repeated goto to a
        # target you've ALREADY ARRIVED AT is a no-op loop. Seen live: the model
        # wants to "examine the victim", goto's it, gets arrived:true, but has no
        # examine tool - so it re-goto's forever (the victim is a staged SCENE,
        # not a lootable container, so open/take find nothing). Route a redundant
        # arrival-goto into a "look" - the scene description IS the examination -
        # and mark the spot looked so we don't loop on look either.
        if (isinstance(action, dict) and action.get("type") == "goto"
                and (action.get("name") or action.get("tx") is not None)):
            _pp = state.get("player") or {}
            _px, _py = _pp.get("tx"), _pp.get("ty")
            _tgt = action.get("name") or f"({action.get('tx')},{action.get('ty')})"
            # Are we already essentially at the target? (arrived last turn to the
            # same target, OR the explicit tile is within 1 of us.)
            _at_tile = (action.get("tx") is not None and _px is not None
                        and abs(action["tx"] - _px) <= 1
                        and abs(action.get("ty", _py) - _py) <= 1)
            _arrived_here = (session.get("last_goto_arrived_target") == str(_tgt))
            if _ng:
                # One step off is a real move (a pressure plate, a doorway).
                _at_tile = _at_tile and (action["tx"], action.get("ty", _py)) == (_px, _py)
            if _at_tile or _arrived_here:
                # Say it plainly: a silent goto->look left the model unaware
                # its goto did nothing, so it kept re-issuing it. If the target
                # is something visible, hand over the close look it wanted.
                _exn = str(action.get("name") or "")
                if not _exn and action.get("tx") is not None:
                    # Coordinates of a thing (the portcullis tile): look at it.
                    _exn = next((o.get("name") for o in (state.get("objects") or [])
                                 if _px is not None
                                 and abs(_px + o.get("dx", 99) - action["tx"]) <= 1
                                 and abs(_py + o.get("dy", 99) - action.get("ty", _py)) <= 1
                                 and not o.get("container")), "") or ""
                _ex = _examine_view(state, _exn, exult) if _exn else {}
                if _ex.get("found"):
                    _hand_examine(session, kb, _ex, step)
                session["last_bump"] = (
                    f"You are {_tip('ALREADY ') or 'already '}at {_tgt} - goto did nothing. "
                    + ("A close look at it is under \"examined\". "
                       if _ex.get("found") else "")
                    + _tip("Act on what is here (take/open/talk/read), or goto a "
                           "DIFFERENT place."))
                _looked = session.get("looked_at_target")
                if _ng:
                    # Say so (above), but don't swap in a look. A name that only
                    # our map knows means nothing to the engine: stay put.
                    if action.get("tx") is None and not _ex.get("found"):
                        action = {"type": "wait", "_counted": True}
                elif _looked == str(_tgt):
                    # Already looked here last turn too - this spot is examined;
                    # nothing more to learn. Nudge to move on to a new lead.
                    action = {"type": "look"}
                    reason = "(guard) already examined here; look then move on"
                else:
                    action = {"type": "look"}
                    reason = f"examine {_tgt} (you are already here)"
                    session["looked_at_target"] = str(_tgt)
                _orig_action = dict(action)
                _orig_reason = reason
        # (n/s/e/w/ne/nw/se/sw, optional "steps") OR game-tile "tx"/"ty".
        # Models often emit a delta {"dx":..,"dy":..} instead; translate that to
        # an absolute game-tile move (current tile + delta) - purely tile-based,
        # no screen coordinates involved.
        if isinstance(action, dict) and action.get("type") == "move" \
                and "dir" not in action and "tx" not in action \
                and ("dx" in action or "dy" in action):
            try:
                dx = int(action.get("dx", 0))
                dy = int(action.get("dy", 0))
            except (TypeError, ValueError):
                dx = dy = 0
            p = state.get("player") or {}
            if dx == 0 and dy == 0:
                action = {"type": "wait"}
                reason = f"{reason} [move by 0 -> stayed put]"
            elif p.get("tx") is not None:
                action = {"type": "move",
                          "tx": int(p["tx"]) + dx, "ty": int(p["ty"]) + dy}
                reason = f"{reason} [-> tile ({action['tx']},{action['ty']})]"
            else:
                action = {"type": "move", "dir": _delta_to_dir(dx, dy)}
                reason = f"{reason} [-> {action['dir']}]"
            _orig_action = dict(action)    # same move, in the engine's terms
            _orig_reason = reason
        # Conversation normalizer: while an NPC's answer menu is on screen, the
        # ONLY action the engine accepts is "answer" (by index or text). Some
        # models emit invented shapes ({"type":"say",...}, {"type":"talk",
        # "option":...}, or a "move" with dx/dy) which the bridge rejects, so the
        # dialog never advances and the agent gets stuck. Coerce those into a
        # valid "answer" against the live answer list.
        if state.get("conversation_active") and isinstance(action, dict):
            answers = state.get("answers") or []
            atype = action.get("type")
            # Coerce when NOT an answer, OR when it's an "answer" that lacks a
            # usable index/text but carries a topic/option string (models often
            # send {"type":"answer","topic":"name"} which the engine rejects as
            # "answer out of range" since it wants an integer index).
            answer_needs_fix = (
                atype == "answer"
                and not isinstance(action.get("index"), int)
                and not action.get("text"))
            if atype != "answer" or answer_needs_fix:
                # Pull whatever text the model intended to say/pick.
                want = (action.get("text") or action.get("option")
                        or action.get("topic") or action.get("target_topic") or "")
                want = str(want).strip().lower()
                chosen = None
                if want and answers:
                    # Exact, then substring match against the offered options.
                    for i, a in enumerate(answers):
                        if str(a).strip().lower() == want:
                            chosen = i
                            break
                    if chosen is None:
                        for i, a in enumerate(answers):
                            if want in str(a).strip().lower():
                                chosen = i
                                break
                if chosen is not None and _ng:
                    # It named an offered answer, just not as an index.
                    action = {"type": "answer", "index": chosen}
                    _orig_action = dict(action)
                elif chosen is not None:
                    action = {"type": "answer", "index": chosen}
                    reason = f"(guard) coerced '{atype}' -> answer #{chosen} ({answers[chosen]})"
                elif _ng:
                    pass    # its own action goes through; the engine says why not
                elif answers:
                    # Unknown/none matched: if the model was trying to leave
                    # (say/bye/leave/goto/move away), pick an exit option if one
                    # is offered, else advance/first option to keep dialog moving.
                    leave_words = ("bye", "leave", "goodbye", "farewell")
                    exit_idx = next(
                        (i for i, a in enumerate(answers)
                         if any(w in str(a).strip().lower() for w in leave_words)),
                        None)
                    if atype in ("say", "goto", "move", "stop") and exit_idx is not None:
                        action = {"type": "answer", "index": exit_idx}
                        reason = f"(guard) '{atype}' in conversation -> leaving via answer #{exit_idx} ({answers[exit_idx]})"
                    else:
                        action = {"type": "answer", "index": 0}
                        reason = f"(guard) invalid '{atype}' in conversation -> answer #0 ({answers[0]})"
                else:
                    # No answer list yet (NPC still talking) -> advance text.
                    action = {"type": "continue"}
                    reason = f"(guard) '{atype}' but no answers yet -> continue"
        # Honor the blocked-breaker: if the last few moves were blocked (e.g.
        # stairs approached from the wrong side - they only climb from the
        # bottom step), and the model is AGAIN trying to move/goto the same way,
        # override with a committed explore AWAY so it can re-approach from a
        # different side or pursue the goal elsewhere.
        if session.pop("force_explore_next", False) and not _ng:
            if isinstance(action, dict) and action.get("type") in ("move", "goto"):
                action = _explore_far(state, session, True)
                reason = "(guard) previous route impassable; exploring away to re-approach"
                print(f"[{step:03d}] blocked-breaker: exploring away from impassable route")
        # Repeated-goal detector: if the model keeps stating the SAME short goal
        # turn after turn, it is likely re-deriving a goal instead of consulting
        # what it already knows. Set an advisory review-nudge for NEXT turn
        # (self-sufficiency: point it at its own quests/recall tools; let it
        # decide). Normalise the reason to a short key.
        _rkey = re.sub(r"[^a-z ]", "", (reason or "").lower()).strip()[:40]
        _rkey = re.sub(r"\s+", " ", _rkey)
        if (_rkey and not _rkey.startswith("guard")
                and not (isinstance(action, dict) and action.get("type") == "continue")):
            _hist = session.setdefault("reason_hist", [])
            _hist.append(_rkey)
            del _hist[:-6]
            # Count near-identical recent goals (share the first 3 words).
            _head = " ".join(_rkey.split()[:3])
            _reps = sum(1 for r in _hist if " ".join(r.split()[:3]) == _head)
            # ...but saying the same thing while covering ground is travelling,
            # not being stuck (it fired on every leg of the road to Britain).
            _pp = state.get("player") or {}
            _ph = session.setdefault("reason_pos", [])
            _ph.append((_pp.get("tx", 0), _pp.get("ty", 0)))
            del _ph[:-4]
            _moved = max(abs(_ph[-1][0] - _ph[0][0]), abs(_ph[-1][1] - _ph[0][1]))
            if _reps >= 3 and _moved < 12:
                session["review_nudge"] = (
                    f"You have repeated the goal '{reason[:40]}' several turns. If "
                    "it's not working, you may have already done it or be missing "
                    "info: use the 'quests' tool to review your quest log, or "
                    "'recall' to check your notes on an NPC/topic, then pick a "
                    "DIFFERENT approach. Consulting your own memory is a valid move.")
                session["reason_hist"] = []
        # Feed the FULL context to the GUI so the "Show context" button can
        # display exactly what the model saw this turn (system + user + reply).
        if window.available:
            window.set_context_dump(
                f"===== TURN {kb.turn_counter} =====\n"
                f"----- SYSTEM PROMPT -----\n{prompt_for_state(state)}\n\n"
                f"----- USER (per-turn state) -----\n{_user}\n\n"
                f"----- MODEL REPLY -----\n{reply}\n")
        # Tool-call stats: count this turn and whether the model's reply parsed
        # (a parse failure means we could not read an action and fell back to
        # wait - visible now as parse-fail in the stats panel).
        parsed_ok = reason != "(could not parse reply)"
        kb.record_turn(parsed_ok)
        # Raw comms log: append the exact prompt+reply for this turn so parse
        # errors can be diagnosed from ground truth. Always logs parse failures;
        # logs everything when --raw-log is set. Written next to the driver.
        if (not parsed_ok) or getattr(args, "raw_log", False):
            try:
                _rl = os.path.join(os.path.dirname(os.path.abspath(__file__)), "raw_comms.log")
                with open(_rl, "a", encoding="utf-8") as _f:
                    _f.write(f"\n===== step {step} | parsed_ok={parsed_ok} | "
                             f"ptok={res.get('prompt_tokens')} rtok={res.get('response_tokens')} "
                             f"retried={res.get('retried')} dropped_json={res.get('dropped_json')} =====\n")
                    _f.write("----- USER PROMPT -----\n" + _user + "\n")
                    _f.write("----- RAW REPLY -----\n" + repr(reply) + "\n")
            except OSError:
                pass
        if not parsed_ok:
            print(f"[{step:03d}] parse-fail: {reply[:120]!r}")
        # Inline quest capture: the model may include a "new_quest" (or "quests")
        # field ALONGSIDE its action, so it can record a goal WITHOUT spending
        # its one game action on a journal tool. Accept a dict or list of dicts
        # with at least a title; also accept "resolve_quest" to mark one done.
        try:
            _obj = json.loads(reply)
        except Exception:
            _obj = None
        if isinstance(_obj, dict):
            _q1 = _obj.get("quest")
            for q in (_q1 if isinstance(_q1, list) else [_q1]):
                if isinstance(q, dict):     # other names for the same things
                    for _k, _alts in (("title", ("name", "quest")),
                                      ("next", ("step", "next_step"))):
                        if not q.get(_k):
                            q[_k] = next((q[a] for a in _alts if q.get(a)), None)
                if not (isinstance(q, dict) and str(q.get("title") or "").strip()):
                    if q:
                        session["last_bump"] = 'Your "quest" was not noted: it needs a "title".'
                    continue
                _t = str(q["title"]).strip()
                _is_new = kb.find_quest(_t) is None
                if _is_new:
                    kb.add_quest(title=_t, priority=q.get("priority") or 5)
                kb.update_quest(_t, priority=q.get("priority"), notes=q.get("notes"),
                                next_step=q.get("next") or "", where=q.get("where") or "",
                                who=q.get("who") or "", why=q.get("why") or "",
                                status="done" if q.get("done") else None)
                kb.record_tool("quest", True)
                if q.get("done"):
                    kb.reset_talk_gate()
                    kb.record_action(f"marked quest DONE: {_t}", reason=reason or "")
                print(f"[{step:03d}] quest {'added' if _is_new else 'changed'}: {q}")
            _pn = _obj.get("person")
            for n in (_pn if isinstance(_pn, list) else [_pn]):
                if isinstance(n, dict) and n.get("name") and n.get("note"):
                    kb.note_npc(str(n["name"]), str(n["note"]))
                    kb.record_tool("person", True)
                    print(f"[{step:03d}] note on {n['name']}: {n['note']}")
                elif n:
                    session["last_bump"] = ('Your "person" was not noted: it needs a "name" '
                                            'and a "note".')
            _nq = _obj.get("new_quest") or _obj.get("quests")
            _items = _nq if isinstance(_nq, list) else ([_nq] if isinstance(_nq, dict) else [])
            for q in _items:
                if isinstance(q, dict) and q.get("title"):
                    qid = kb.add_quest(title=str(q["title"]),
                                       priority=q.get("priority", 5),
                                       notes=str(q.get("notes", "")),
                                       depends_on=q.get("depends_on"),
                                       status=q.get("status", "active"))
                    kb.record_tool("new_quest", True)
                    print(f"[{step:03d}] inline add_quest: {q['title']!r} -> {qid}")
            _rq = _obj.get("resolve_quest")
            if isinstance(_rq, str) and _rq:
                kb.resolve_quest(_rq)
                kb.reset_talk_gate()
                kb.record_tool("resolve_quest", True)
                # Log the resolution WITH the reason so a premature/false
                # "done" is visible in the temporal memory and can be noticed.
                kb.record_action(f"marked quest DONE: {_rq}", reason=reason or "")
                print(f"[{step:03d}] inline resolve_quest: {_rq}")
            # Inline drop_quest: REMOVE a redundant/obsolete quest (not the same
            # as resolving - use this to consolidate duplicates or discard a goal
            # that's no longer relevant). Accepts a title/id or a list.
            _dq = _obj.get("drop_quest") or _obj.get("remove_quest")
            _dq_items = _dq if isinstance(_dq, list) else ([_dq] if _dq else [])
            for _d in _dq_items:
                if isinstance(_d, str) and _d.strip():
                    if kb.drop_quest(_d):
                        kb.record_tool("drop_quest", True)
                        print(f"[{step:03d}] inline drop_quest: {_d}")
            # Inline consolidate_notes: the LLM rewrites an NPC's notes to a
            # pruned/merged version. {"consolidate_notes": {"npc": "...",
            # "notes": "..."|[...]}} or a list of such. Lets it clean up notes it
            # only ever appended to.
            _cn = _obj.get("consolidate_notes")
            _cn_items = _cn if isinstance(_cn, list) else ([_cn] if _cn else [])
            for _c in _cn_items:
                if isinstance(_c, dict) and _c.get("npc"):
                    if kb.consolidate_notes(str(_c["npc"]), _c.get("notes", "")):
                        kb.record_tool("consolidate_notes", True)
                        print(f"[{step:03d}] inline consolidate_notes: {_c['npc']}")
            # Inline LLM-authored TOPICS: {"topic":"Fellowship","note":"..."} or a
            # list. Topics now come ONLY from the LLM, so the topic list shows
            # its own thinking accumulating over time.
            _tp = _obj.get("topic") or _obj.get("topics") or _obj.get("add_topic")
            _tp_items = _tp if isinstance(_tp, list) else ([_tp] if _tp else [])
            # A bare "note" beside the action: it belongs to the topic named next
            # to it; with none there is nothing to file it under, and it must not
            # vanish without a word.
            _ln = _obj.get("note")
            if isinstance(_ln, str) and _ln.strip():
                if len(_tp_items) == 1 and isinstance(_tp_items[0], str):
                    _tp_items = [{"name": _tp_items[0], "note": _ln}]
                else:
                    session["last_bump"] = (
                        'Your "note" was NOT kept: say what it is about - "topic": '
                        '{"name": "...", "note": "..."} or "person": {"name": "...", '
                        '"note": "..."}.')
            for t in _tp_items:
                if isinstance(t, dict) and (t.get("name") or t.get("topic")):
                    tname = str(t.get("name") or t.get("topic"))
                    tkey = kb.add_topic(tname, str(t.get("note", "")), step)
                    kb.record_tool("topic", True)
                    print(f"[{step:03d}] inline add_topic: {tname!r} -> {tkey}")
                elif isinstance(t, str) and t.strip():
                    kb.add_topic(t.strip(), "", step)
                    kb.record_tool("topic", True)
            # Inline PLOT SUMMARY: the LLM maintains a running "story so far" it
            # keeps updated. Replaces the bounded summary that's always in
            # context (for detail it uses recall/quests). Accept a few key names.
            _ps = _obj.get("plot_summary") or _obj.get("story_so_far") or _obj.get("summary")
            if isinstance(_ps, str) and _ps.strip():
                kb.set_plot_summary(_ps)
                kb.record_tool("plot_summary", True)
                print(f"[{step:03d}] plot summary updated ({len(_ps)} chars)")
            # Inline current-quest declaration: the agent tells us which quest it
            # is working on. Tagged onto the action log (shows quest switches).
            _cq = _obj.get("set_current_quest") or _obj.get("current_quest")
            if isinstance(_cq, str) and _cq.strip():
                _known = kb.find_quest(_cq)
                if _known is not None:
                    _cq = _known["title"]
                if _cq.strip() != (kb.current_quest or ""):
                    kb.set_current_quest(_cq)
                    kb.record_tool("set_current_quest", True)
                    print(f"[{step:03d}] current quest -> {_cq}")
        if getattr(args, "overlay_file", None):     # say why, then do it
            _write_overlay(args.overlay_file, step, action, session.get("own_reason", ""),
                           plan=kb.plan_line())
        # Track context usage so we can see if the prompt is bloating/truncating.
        pt = res.get("prompt_tokens", 0)
        session["last_prompt_tokens"] = pt
        pct = int(100 * pt / ctx_max) if ctx_max else 0
        session["last_ctx"] = (f"context: {pt} prompt + {res.get('response_tokens',0)} resp "
                               f"tok / {ctx_max} ({pct}%)  squeeze={squeeze}")
        if pt > 0.9 * ctx_max:
            print(f"[{step:03d}] WARNING: prompt {pt} tok near context limit {ctx_max}")
        if window.available:
            window.set_context(pct, f"{pt} prompt + {res.get('response_tokens',0)} resp / {ctx_max} tok ({pct}%)")
            # Reasoning column: ONLY the parsed short reason (never the raw JSON
            # reply, which is noise). Empty reason -> blank, not the reply dump.
            window.set_thinking(reason if reason else "")
            # Raw model thinking (reasoning-model chain-of-thought) if present -
            # goes to the Thought column; empty for think-off models like qwen.
            _thk = res.get("thinking") if isinstance(res, dict) else None
            if _thk:
                window.set_thought(_thk)
    # Stash the model's raw thinking (if any) for the stream overlay. Empty for
    # think-off models (e.g. our Granite with think=false); populated for
    # reasoning models. Read by _write_overlay at the end of the turn.
    session["last_thinking"] = (res.get("thinking") if isinstance(res, dict) else "") or ""

    if window.available and args.dry_run:
        window.set_thinking(reason)

    # --- "recall": retrieve the FULL saved dialogue tree for a character -
    #     everything they said (their transcript), topics already asked, and
    #     topics still unasked. Does not advance the game; the result is shown
    #     in next turn's observation as "recalled" so the agent can remember,
    #     e.g., the Mayor's instructions from a past run.
    if isinstance(action, dict) and action.get("type") == "quests":
        # Pull the FULL quest log on demand (kept compact in the always-on
        # state). With {"finished": true} review COMPLETED quests instead of
        # open ones - so you can see what you've already accomplished, avoid
        # re-adding done goals, and curate your log. Shown next turn as
        # "quest_detail".
        if action.get("finished") or action.get("done"):
            session["quest_detail"] = {"finished": kb.finished_quests_detail(40)}
            kb.record_action("reviewed FINISHED quests")
            _lbl = "[quests] reviewed finished quests"
            reason = "(reviewed my finished quests)"
        else:
            session["quest_detail"] = kb.quest_view(max_open=20)
            kb.record_action("reviewed quest log")
            _lbl = "[quests] reviewed full quest log"
            reason = "(reviewed my quest log)"
        if window.available:
            window.set_action(_lbl)
        print(f"[{step:03d}] quests: reviewed ({'finished' if action.get('finished') else 'open'})")
        kb.record_tool("quests", True)
        action = {"type": "wait", "_counted": True}

    # MAP tool: a town-scale overview of where you are and what you've explored,
    # with labeled landmarks - for orientation relative to the whole town/area
    # (the screen grid only shows a small radius). Shown next turn as area_map.
    if isinstance(action, dict) and action.get("type") == "map":
        _pp = state.get("player") or {}
        _reg = str(state.get("map_num", "world"))
        _win = kb.area_window(_pp.get("tx", 0), _pp.get("ty", 0), _reg)
        _land = exult.act(_win["ask"])
        if not _land.get("ok"):
            print(f"[{step:03d}] map: no survey of the land: {_land}")
        session["area_map"] = kb.render_area_map(
            _pp.get("tx", 0), _pp.get("ty", 0), _reg, survey=_land, window=_win)
        kb.record_action("checked the area map")
        if window.available:
            window.set_action("[map] reviewed the area map")
        print(f"[{step:03d}] map: rendered area overview")
        kb.record_tool("map", True)
        action = {"type": "wait", "_counted": True}
        reason = "(checked the area map to orient myself)"

    # LOCAL_MAP tool: the engine's z-slice grid around the avatar, on demand.
    # Not part of the always-on prompt (models read ASCII maps poorly when it's
    # always there); when asked for, it comes with its legend + how to read it.
    if isinstance(action, dict) and action.get("type") == "examine":
        _nm = str(action.get("name") or action.get("target") or "").strip()
        _hand_examine(session, kb, _examine_view(state, _nm, exult), step)
        kb.record_action(f"examined {_nm}")
        # A close look means seeing it. The text knew a "victim" lay there, not
        # how the body had been left.
        if session["examined"].get("found") and getattr(args, "vision", False):
            session["want_screenshot"] = True
            session["shot_of"] = session["examined"].get("name") or _nm
        if window.available:
            window.set_action(f"[examine] {_nm}")
        print(f"[{step:03d}] examine {_nm}: found={session['examined'].get('found')}")
        kb.record_tool("examine", bool(session["examined"].get("found")))
        action = {"type": "wait", "_counted": True}
        reason = f"(examined {_nm})"

    if isinstance(action, dict) and action.get("type") == "explore":
        _dir = str(action.get("dir") or action.get("direction") or "")
        _t = _explore_target(state, kb, _dir)
        if _t and state.get("_explore_road"):
            # Following a road: keep walking it, a screenful at a time, until
            # something worth a decision turns up (someone new, a building,
            # trouble, a hurt, or the road giving out) - one turn, not twenty.
            _hops = 0
            _who = {n.get("name") for n in state.get("nearby") or []}
            _hp0 = (state.get("player") or {}).get("hp")
            _nb0 = len(getattr(kb, "buildings", {}))
            _px0 = (state.get("player") or {}).get("tx", 0)
            _py0 = (state.get("player") or {}).get("ty", 0)
            _sx0, _sy0 = _px0, _py0
            _wd = _COMPASS.get(_dir.lower().strip())
            while _hops < 10:
                try:
                    session["goto_target"] = (
                        _t[0], _t[1], "", (state.get("player") or {}).get("tz", 0) or 0)
                    exult.act({"type": "goto", "tx": _t[0], "ty": _t[1]})
                    _wait_for_arrival(exult, window, kb, args, step, session)
                    _st2 = exult.observe()
                    _apply_perception(_st2, kb, session)
                except Exception as _fe:
                    print(f"[{step:03d}] road-follow stopped: {_fe!r}")
                    break
                _hops += 1
                _p2 = _st2.get("player") or {}
                if (_st2.get("in_combat") or _st2.get("conversation_in_progress")
                        or (_p2.get("hp") or 0) < (_hp0 or 0)
                        or {n.get("name") for n in _st2.get("nearby") or []} - _who
                        or len(getattr(kb, "buildings", {})) > _nb0):
                    break
                _st2.pop("_explore_road", None)
                _hd = (_p2.get("tx", 0) - _px0, _p2.get("ty", 0) - _py0)
                _px0, _py0 = _p2.get("tx", 0), _p2.get("ty", 0)
                if max(abs(_hd[0]), abs(_hd[1])) < 3:
                    break              # not getting anywhere
                # A country road bends and you follow it; a town's streets are
                # a grid, and "explore n" turned a corner and went 95 tiles
                # EAST. Stop once you have drifted well off the way asked.
                if _wd:
                    _tdx, _tdy = _px0 - _sx0, _py0 - _sy0
                    _wl = (_wd[0] ** 2 + _wd[1] ** 2) ** 0.5
                    _fwd = (_tdx * _wd[0] + _tdy * _wd[1]) / _wl
                    _lat = abs(_tdx * _wd[1] - _tdy * _wd[0]) / _wl
                    if _lat > 25 and _lat > 1.5 * max(_fwd, 0):
                        session["last_bump"] = (session.get("last_bump") or "") + (
                            f" The road turned away from {_dir}: you have come "
                            f"{int(_lat)} tiles sideways and only {int(max(_fwd, 0))} "
                            f"{_dir}." + _tip(" Pick the way on from here."))
                        break
                _n2 = _explore_target(_st2, kb, _dir, heading=_hd)
                if not _n2 or not _st2.get("_explore_road"):
                    break
                _t = _n2
            print(f"[{step:03d}] explore {_dir}: followed the road {_hops} stretch(es)")
            action = {"type": "wait", "_counted": True}
            reason = f"{reason} [explore {_dir} -> followed the road]"
            session["last_bump"] = (session.get("last_bump") or "") + (
                f" You followed the road {_dir} and stopped here"
                + (_tip(" - look at what is around you now") + "."))
        elif _t:
            action = {"type": "goto", "tx": _t[0], "ty": _t[1]}
            reason = (f"{reason} [explore{' ' + _dir if _dir else ''} -> "
                      f"unexplored ground at ({_t[0]},{_t[1]})]")
        else:
            action = {"type": "wait", "_counted": True}
            session["last_bump"] = (
                "explore: everywhere within reach" + (f" to the {_dir}" if _dir else "")
                + " is already explored."
                + _tip(" Try another direction, or ask someone where the place is."))
        kb.record_tool("explore", bool(_t))
        print(f"[{step:03d}] explore {_dir or 'any'} -> {_t}")
        _orig_action = dict(action)    # the model's own choice: keep it
        _orig_reason = reason

    if isinstance(action, dict) and action.get("type") == "screenshot":
        if getattr(args, "vision", False):
            session["want_screenshot"] = True    # taken right before next call
            reason = "(took a screenshot - it's attached to my next turn)"
        else:
            session["last_bump"] = ("screenshot: this model can't see images."
                                    + _tip(" Use look, examine or local_map instead."))
            reason = "(screenshot unavailable - model can't see images)"
        kb.record_action("looked at the screen")
        kb.record_tool("screenshot", bool(getattr(args, "vision", False)))
        print(f"[{step:03d}] screenshot requested (vision={getattr(args, 'vision', False)})")
        action = {"type": "wait", "_counted": True}

    if isinstance(action, dict) and action.get("type") == "local_map":
        session["local_map"] = _local_map_view(exult.act({"type": "survey"}), kb)
        kb.record_action("checked the local map")
        if window.available:
            window.set_action("[local_map] reviewed the local map")
        print(f"[{step:03d}] local_map: rendered")
        kb.record_tool("local_map", True)
        action = {"type": "wait", "_counted": True}
        reason = "(checked the local map)"

    if isinstance(action, dict) and action.get("type") == "recall":
        who = str(next((action[k] for k in ("name", "npc", "topic", "location", "query",
                                            "about", "subject", "quest", "text")
                        if action.get(k)), "")).strip()
        if not who:
            session["last_bump"] = 'recall needs a "name": whom or what to recall.'
        rec = kb.recall(who)
        session["recalled"] = rec
        # Same subject, same answer as last time: say so. qwen3.8 recalled
        # "Christopher's son" every turn for 100+ turns hoping notes would
        # reveal where he is.
        _sig = json.dumps(rec, sort_keys=True, default=str)[:4000]
        _prev = session.setdefault("recall_seen", {})
        if who and _prev.get(who.lower()) == _sig:
            session["last_bump"] = (
                f"You already recalled '{who}' and nothing has changed since."
                + _tip(" Your notes can't tell you more. Find out by DOING something: talk to "
                "people you haven't met (or ask those you have about the "
                "murder and the people involved), or explore buildings where "
                "they might live or work."))
        _prev[who.lower()] = _sig
        kb.record_action(f"recalled {who}")
        if window.available:
            window.set_action(f"[recall] {who}: {rec}")
        print(f"[{step:03d}] recall {who}: known={rec.get('known')}")
        kb.record_tool("recall", True)
        action = {"type": "wait", "_counted": True}
        reason = f"(recalled {who})"

    # --- "map" / "annotate": the agent's own GAZETTEER. Index a location by
    #     NAME with coordinates (x,y[,z]) - defaults to the avatar's current
    #     tile if none given - so it can build its own mental map of places and
    #     'goto <name>' or 'recall <name>' them later. ("annotate" is a synonym.)
    if isinstance(action, dict) and action.get("type") in ("map", "annotate", "mark"):
        label = str(action.get("label") or action.get("name")
                    or action.get("location") or "").strip()
        pp = state.get("player") or {}
        tx = action.get("tx", action.get("x", pp.get("tx", 0)))
        ty = action.get("ty", action.get("y", pp.get("ty", 0)))
        if label:
            kb.record_place(label, tx, ty, kind=str(action.get("kind") or "marked"),
                            note=str(action.get("note", "")))
            kb.record_action(f"mapped '{label}' @({tx},{ty})")
            if window.available:
                window.set_action(f"[map] {label} @ ({tx},{ty})")
            print(f"[{step:03d}] map: {label} @ ({tx},{ty})")
        kb.record_tool("map", True)
        action = {"type": "wait", "_counted": True}
        reason = f"(mapped '{label}' @({tx},{ty}))"

    # --- "look": produce a detailed description of the surroundings. It does
    #     not advance the game; we record it so the model sees it next turn and
    #     avoids looking repeatedly.
    if isinstance(action, dict) and action.get("type") == "look":
        # If we just looked and haven't moved, looking again is wasted - the
        # scene is unchanged. Redirect a repeat look into real progress.
        _recent = kb.action_view(3)
        _pp = state.get("player") or {}
        _here = (_pp.get("tx"), _pp.get("ty"))
        if (not _ng and _recent and _recent[-1] == "looked around"
                and session.get("last_look_pos") == _here):
            action = _explore_far(state, session, session.get("stuck_count", 0) >= 3)
            reason = "(guard) already looked here; exploring instead of looking again"
        else:
            desc = describe_scene(state, kb)
            kb.record_action("looked around")
            session["last_look"] = desc
            session["last_look_pos"] = _here
            if window.available:
                window.set_action("[look]\n" + desc[:1500])
            print(f"[{step:03d}] look:\n{desc}")
            # Fall through to a light action so the turn still progresses.
            kb.record_tool("look", True)
            action = {"type": "wait", "_counted": True}
            reason = "(looked around; see description)"

    # --- Journal meta-tools: update the KB, then take a game action too. ---
    if isinstance(action, dict) and action.get("type") in META_TOOLS:
        note = _apply_meta(action, kb)
        kb.record_tool(str(action.get("type")), True)
        if window.available:
            window.set_action(f"[journal] {note}\n{json.dumps(action)}")
        print(f"[{step:03d}] journal: {note} :: {reason!r}")
        # Meta-tools don't advance the game; fall through with a light game
        # action so the turn still does something useful.
        action = {"type": "wait", "_counted": True}
        reason = f"(after {note})"

    # --- Driver-side guards to keep behavior sane ------------------------
    MAX_TALKS = 3              # re-talk limit *since last progress* (resets on
                               # meaningful progress so NPCs can be revisited)
    MAX_CONVO_TURNS = 30       # hard cap; a thorough NPC (ask every topic, each
                               # = answer+space) needs many turns. The topic-
                               # aware end-guard closes sooner when topics are
                               # exhausted, so this is just a runaway backstop.
    def talked(nm):
        return kb.talked_recently(nm)

    def exhausted(nm):
        # True if this NPC is tapped out either since last progress OR by total
        # talk count (the hard cap). Used by the anti-re-talk guards so a heavily
        # talked NPC (e.g. Johnson x44) is not re-approached after progress
        # resets the per-epoch counter.
        return bool(nm) and kb.talk_status(nm) == "exhausted"

    in_convo = bool(state.get("conversation_in_progress"))
    answers = state.get("answers") or []

    # Global stuck detection: if the avatar's tile hasn't changed for several
    # turns while not in a conversation, we're wedged (e.g. against the ocean
    # or a wall). Track this so exploration can pick a genuinely new heading.
    p_now = state.get("player") or {}
    pos_now = (p_now.get("tx"), p_now.get("ty"))
    if in_convo:
        session["stuck_count"] = 0
    elif pos_now == session.get("last_pos"):
        session["stuck_count"] = session.get("stuck_count", 0) + 1
    else:
        session["stuck_count"] = 0
    session["last_pos"] = pos_now
    wedged = session.get("stuck_count", 0) >= 3
    # Also detect the specific "same action, no progress" trap (e.g. repeating a
    # goto that silently fails): if position is unchanged across recent turns
    # regardless of conversation, treat as wedged too.
    hist = session.setdefault("pos_hist", [])
    hist.append(pos_now)
    if len(hist) > 6:
        hist.pop(0)
    if len(hist) >= 5 and len(set(hist)) == 1 and pos_now[0] is not None and not in_convo:
        wedged = True
    # Range-based oscillation: positions bouncing within a tiny bounding box
    # (e.g. a goto to an UNREACHABLE target that always stops 1-3 tiles short,
    # ping-ponging 1086<->1088). stuck_count misses this (position changes each
    # turn), so detect a small span over recent history and treat as wedged.
    if (len(hist) >= 5 and pos_now[0] is not None and not in_convo):
        _hx = [h[0] for h in hist if h[0] is not None]
        _hy = [h[1] for h in hist if h[1] is not None]
        if _hx and max(max(_hx) - min(_hx), max(_hy) - min(_hy)) <= 3:
            wedged = True
    if not wedged:
        session["wedge_try"] = 0

    # Track how long we've been in the current conversation, and which answer
    # choices we've already picked, so we can detect a loop and bail out.
    if in_convo:
        if state.get("conversation_active"):     # a choice, not a page of speech
            session["convo_turns"] = session.get("convo_turns", 0) + 1
    else:
        session["convo_turns"] = 0
        session["picked_answers"] = set()
        session["same_answer_n"] = 0
        session["last_answer_idx"] = None

    def _bye_action():
        """Choose the answer that ends the conversation ('bye'/'leave'/last)."""
        low = [a.lower() for a in answers]
        for kw in ("bye", "leave", "farewell", "goodbye", "nothing", "done"):
            for i, a in enumerate(low):
                if kw in a:
                    return {"type": "answer", "index": i}
        # Fall back to the last option (usually the exit), else press escape.
        if answers:
            return {"type": "answer", "index": len(answers) - 1}
        return {"type": "dismiss"}

    # 0a) A numeric slider prompt is up: answer it. Use the model's value if it
    #     chose set_number, else default to a sensible amount (the max, i.e.
    #     "all"). This prevents getting stuck on the slider/checkbox GUI.
    if state.get("number_prompt"):
        lo = state.get("number_min", 0)
        hi = state.get("number_max", lo)
        if isinstance(action, dict) and action.get("type") == "set_number" \
                and isinstance(action.get("value"), int):
            val = max(lo, min(hi, action["value"]))
        else:
            # Ask before guessing: this silently answered the Mayor's map
            # question with "210" three times and lost the password.
            session["number_ignored"] = session.get("number_ignored", 0) + 1
            if _ng or session["number_ignored"] <= 2:
                session["last_bump"] = (
                    "A NUMBER is being asked for (see number_question). Your "
                    f"'{action.get('type') if isinstance(action, dict) else action}' "
                    'did nothing. Reply {"type":"set_number","value":N}.')
                print(f"[{step:03d}] number_prompt: model sent {action}; asking again")
                time.sleep(args.delay)
                return
            val = hi  # still ignored: take the full/maximum amount
        session["number_ignored"] = 0
        exult.act({"type": "set_number", "value": val})
        if window.available:
            window.set_action(f'{{"type":"set_number","value":{val}}}')
        print(f"[{step:03d}] number_prompt -> set_number {val} (range {lo}-{hi})")
        time.sleep(args.delay)
        return

    # 0b) A container/body gump is open (blocks movement). Let the model take
    #     or close it, but if it dithers (or does anything else), auto-loot the
    #     remaining contents then close so it never gets stuck at an open bag.
    if (state.get("map_open") and isinstance(action, dict)
            and action.get("type") not in ("close", "dismiss", "wait", "screenshot")):
        # The map is up until put away, and nothing else can be done with it
        # in your hands: fold it, then do what was asked.
        try:
            exult.act({"type": "close"})
            time.sleep(0.4)
        except Exception:
            pass
        print(f"[{step:03d}] map was open: put it away before '{action.get('type')}'")
    if (state.get("gump_open") and not state.get("conversation_in_progress")
            and isinstance(action, dict) and action.get("type") != "close"):
        # A container window is open and blocks movement. This used to REPLACE
        # the model's action with an unlogged take/close and end the turn, so
        # whatever it did after opening anything vanished without a trace.
        # Close the window and let its own action run normally (take/loot
        # reach into a nearby container by name; no window needed).
        try:
            _cl = exult.act({"type": "close"})
            if isinstance(_cl, dict) and _cl.get("closed"):
                time.sleep(0.4)    # closed by a key press: give it a moment
        except Exception:
            pass
        print(f"[{step:03d}] container window was open: closed it before "
              f"'{action.get('type')}'")
        session["gump_wait"] = 0
        session["gump_taken"] = set()
        state["gump_open"] = False
    if state.get("gump_open") and not state.get("conversation_in_progress"):
        act_type = action.get("type") if isinstance(action, dict) else None
        if _ng or act_type in ("take", "close", "equip"):
            pass  # let the model's own take/close/equip proceed
        else:
            session["gump_wait"] = session.get("gump_wait", 0) + 1
            # Loot ONLY the container whose gump is actually open (reported as
            # gump_contents by the engine), not every nearby container - that
            # bug made us 'take torch/scroll' from a different bag when the open
            # body was already empty.
            loot = list(state.get("gump_contents") or [])
            already = session.setdefault("gump_taken", set())
            todo = [c for c in loot if c not in already]
            if todo and session["gump_wait"] <= 6:
                item = todo[0]
                already.add(item)
                action = {"type": "take", "name": item}
                reason = f"(guard) container open; taking {item}"
            else:
                action = {"type": "close"}
                reason = "(guard) done looting; closing container"
                session["gump_wait"] = 0
                session["gump_taken"] = set()
                _pp = state.get("player") or {}
                looted = session.setdefault("looted_spots", set())
                looted.add((_pp.get("tx"), _pp.get("ty")))
        # CRITICAL: a gump BLOCKS movement - the avatar cannot walk until it is
        # closed. Execute the take/close/equip NOW and end the turn so the later
        # wedge/goto/move guards can't clobber it with a movement action that
        # would silently no-op (this was the 'tried to move before closing the
        # body' + stuck-in-place bug).
        _atype = action.get("type") if isinstance(action, dict) else "?"
        result = exult.act(action)
        print(f"[{step:03d}] container window open: {action} -> {result}")
        kb.record_tool(_atype, result.get("ok") if isinstance(result, dict) else None)
        session["last_action_type"] = _atype
        _gc = _guard_category(reason)
        if _gc:
            kb.record_guard(_gc)
        if window.available:
            window.set_action(_action_phrase(action))
            window.set_thinking(reason)
        return
    else:
        session["gump_wait"] = 0
        session["gump_taken"] = set()

    # 0-pre) LEAVING LATCH: once we decide to end a conversation, keep driving
    #   toward closing it every turn until it is actually closed. Conversations
    #   are unreliable to end (picking 'bye' shows a farewell line, needs a
    #   space, and sometimes re-opens the choice list). Without a latch the
    #   model re-engages a topic and we get stuck. While leaving: if choices are
    #   up, pick the bye/exit answer; if a text page is up, space past it; when
    #   in_progress goes false, clear the latch.
    if session.get("leaving") and not _ng:
        if not state.get("conversation_in_progress") or state.get("number_prompt"):
            session["leaving"] = False
        else:
            if state.get("conversation_active") and answers:
                action = _bye_action()
                reason = "(guard) leaving: choosing exit reply"
            else:
                action = {"type": "continue"}
                reason = "(guard) leaving: clearing dialog text"
            # Safety: if we've been "leaving" too many turns, force escape.
            session["leaving_n"] = session.get("leaving_n", 0) + 1
            if session["leaving_n"] > 8:
                action = {"type": "dismiss"}
                reason = "(guard) leaving: forcing escape"
                session["leaving_n"] = 0
            # Skip the rest of the conversation guards this turn.
            print(f"[{step:03d}] conversation guard (leaving): {action}")
            _atype = action.get("type") if isinstance(action, dict) else "?"
            if _atype == "talk":
                tname = action.get("name", "")
                if tname:
                    kb.mark_talked(tname); session["current_npc"] = tname
                result = exult.talk(tname)
            else:
                result = exult.act(action)
            kb.record_tool(_atype, result.get("ok") if isinstance(result, dict) else None)
            _gc = _guard_category(reason)
            if _gc:
                kb.record_guard(_gc)
            if window.available:
                window.set_action(_action_phrase(action))
                window.set_thinking(reason)
            return

    # (There used to be a "loop guard" here that ended conversations it judged
    # too long or repetitive and swapped the model's answer for another. It
    # ended Spark's interview, answered his "May I join?" with No, and took
    # over the Mayor's password quiz. Removed: what to say, and when to stop
    # talking, is the player's call.)

    # 0b) Don't LEAVE a conversation while meaningful topics are unasked - a
    #     thorough player exhausts the dialogue tree. If the model picks a
    #     bye/leave answer but there are still useful unasked topics, redirect
    #     to ask one of them instead. Skip generic closers.
    if (not _ng and state.get("conversation_active") and answers
            and isinstance(action, dict) and action.get("type") == "answer"
            and not session.get("leaving")):
        _ci = action.get("index")
        _choice = answers[_ci].lower() if isinstance(_ci, int) and 0 <= _ci < len(answers) else ""
        _leaving_choice = any(w in _choice for w in ("bye", "leave", "farewell", "goodbye", "nothing"))
        if _leaving_choice:
            _generic = {"name", "job", "bye", "yes", "no", "leave", "farewell",
                        "goodbye", "nothing", "hello"}
            # Unasked, non-generic topics still available in the CURRENT menu.
            cur_npc = session.get("current_npc", "?")
            asked = set((kb.recall_npc(cur_npc) or {}).get("topics_asked", []))
            unasked = [(i, a) for i, a in enumerate(answers)
                       if a.lower() not in _generic and a not in asked]
            # Also allow 'name'/'job' if not yet asked (a thorough player asks).
            basic = [(i, a) for i, a in enumerate(answers)
                     if a.lower() in ("name", "job") and a not in asked]
            pick = unasked or basic
            if pick and session.get("topic_push", 0) < 12:
                session["topic_push"] = session.get("topic_push", 0) + 1
                action = {"type": "answer", "index": pick[0][0]}
                reason = f"(guard) exhausting dialogue: asking '{pick[0][1]}' before leaving"
    if not state.get("conversation_active"):
        session["topic_push"] = 0

    # 1) If a conversation is open but no choices are shown yet, advance text.
    #    But if it has stayed 'in progress' with no choices for many turns
    #    (a hung conversation), Escape out of it instead of pressing space
    #    forever - space isn't advancing it.
    if _ng:
        pass
    elif state.get("conversation_in_progress") and not state.get("conversation_active"):
        cur_text = state.get("npc_text")
        if cur_text == session.get("stuck_convo_text"):
            session["stuck_convo_n"] = session.get("stuck_convo_n", 0) + 1
        else:
            session["stuck_convo_n"] = 0
            session["stuck_convo_text"] = cur_text
        if session.get("stuck_convo_n", 0) >= 10:
            action = {"type": "dismiss"}
            reason = "(guard) conversation hung with no choices; escaping"
            session["stuck_convo_n"] = 0
        else:
            action = {"type": "continue"}
            reason = "(guard) advancing NPC dialog"
    # 0.5) Wedged: try hard to escape. Likely sealed in a building (closed
    #      door) or against terrain. Try in order: open a door, then goto a
    #      ring of far tiles (pathfinder opens doors it walks through), then raw
    #      moves toward open grid tiles.
    elif wedged:
        n = session.get("wedge_try", 0)
        session["wedge_try"] = n + 1
        p = state.get("player") or {}
        px, py = p.get("tx", 0), p.get("ty", 0)
        rows = (state.get("grid") or "").split("\n")
        cx, cy = _grid_center(rows)
        def _cell(dx, dy):
            x, y = cx + dx, cy + dy
            if 0 <= y < len(rows) and 0 <= x < len(rows[y]):
                return rows[y][x]
            return "#"
        WALK = ".*&C/xbnE+"  # walkable-ish: open, items, actors, doors, bodies,
        #                      containers, exits. NOT '~' water, '=' barrier, '#'.
        # Flood-fill from the avatar over walkable cells to find reachable open
        # tiles, then pick the FARTHEST reachable one as a concrete goto target.
        # This escapes tight enclosures (e.g. a fenced murder scene with one
        # gate) far better than blind directional steps or fixed-offset gotos,
        # because it only targets tiles that are actually connected to us.
        from collections import deque as _deque
        seen = {(0, 0)}
        q = _deque([(0, 0)])
        best = None
        best_d = -1
        R = max(cx, cy) if (cx or cy) else 12
        while q:
            dx, dy = q.popleft()
            d = abs(dx) + abs(dy)
            if d > best_d and (dx, dy) != (0, 0):
                best_d, best = d, (dx, dy)
            for ndx, ndy in ((0,-1),(0,1),(1,0),(-1,0)):
                nx, ny = dx+ndx, dy+ndy
                if abs(nx) > R or abs(ny) > R or (nx, ny) in seen:
                    continue
                if _cell(nx, ny) in WALK:
                    seen.add((nx, ny))
                    q.append((nx, ny))
        # If the flood found nothing reachable except through a closed door,
        # open it first; otherwise goto the farthest reachable open tile.
        has_door = any(_cell(dx, dy) == "+"
                       for dx in range(-3, 4) for dy in range(-3, 4))
        # Detect a SMALL-AREA oscillation trap: track recent positions; if the
        # last several turns span only 1-2 distinct tiles, we're bouncing in a
        # pocket even though position "changes" each turn (so a same-tile stall
        # counter would never fire). Force a committed escape then.
        _pp_now = (px, py)
        _wr = session.setdefault("wedge_recent", [])
        _wr.append(_pp_now)
        del _wr[:-8]
        # Range-based oscillation: if the last several positions all fall within
        # a tiny bounding box (<=3 tiles across each axis), we're stuck bouncing
        # even if that's 3-4 distinct tiles (a same-count check missed this).
        if len(_wr) >= 6:
            _xs = [t[0] for t in _wr]
            _ys = [t[1] for t in _wr]
            _span = max(max(_xs) - min(_xs), max(_ys) - min(_ys))
            _oscillating = _span <= 3
        else:
            _oscillating = False
        _force_step = _oscillating
        # NOTE: no special elevated/descend escape here. goto is z-aware - it
        # resolves the destination's elevation (probing down AND up for the
        # nearest standable surface) and the pathfinder climbs/descends stairs
        # as needed. So a plain goto to a ground tile from a wall-top resolves
        # correctly; we don't need a band-aid descend action in the wedge guard.
        if best and best_d >= 3 and _force_step:
            # We're trapped in a tiny pocket but the flood-fill sees a far open
            # tile: commit a goto straight to it and clear the recent buffer so
            # we don't immediately re-trigger.
            session["wedge_recent"] = []
            action = {"type": "goto", "tx": px + best[0], "ty": py + best[1]}
            reason = f"(guard) oscillation trap; committing to far tile ({px+best[0]},{py+best[1]})"
        elif _force_step:
            # Trapped and the visible flood-fill can't find a far tile (a tortuous
            # pocket). Escape via the engine's FULL pathfinder: goto a remembered
            # open place (which uses A* over the whole map, not just the visible
            # grid). Rotate through known places so we don't retry a bad one.
            session["wedge_recent"] = []
            _places = kb.places_view(px, py, limit=8) if kb else []
            _far = [pl for pl in _places
                    if abs(pl.get("dx", 0)) + abs(pl.get("dy", 0)) >= 6]
            _idx = session.get("trap_place_idx", 0)
            if _far:
                _pl = _far[_idx % len(_far)]
                session["trap_place_idx"] = _idx + 1
                _ptx = px + _pl.get("dx", 0)
                _pty = py + _pl.get("dy", 0)
                action = {"type": "goto", "tx": _ptx, "ty": _pty}
                reason = f"(guard) trap; routing to known place '{_pl.get('name')}' via full A*"
            else:
                # No far place known: step toward the single open neighbor.
                _dd = {"n": (0,-1),"s": (0,1),"e": (1,0),"w": (-1,0),
                       "ne": (1,-1),"nw": (-1,-1),"se": (1,1),"sw": (-1,1)}
                _pk = next((d for d, (ddx, ddy) in _dd.items()
                            if _cell(ddx, ddy) in WALK), "w")
                action = {"type": "move", "dir": _pk, "speed": 120}
                reason = f"(guard) trap; stepping {_pk} toward the only opening"
        elif best and best_d >= 2 and not _force_step:
            action = {"type": "goto", "tx": px + best[0], "ty": py + best[1]}
            reason = f"(guard) wedged; flood-fill escape to open tile ({px+best[0]},{py+best[1]})"
        elif (has_door or (state.get("doors") or [])) and not _force_step:
            action = {"type": "open"}
            reason = "(guard) wedged; opening a nearby door to escape"
        else:
            # Truly boxed in on the visible grid - step toward any adjacent
            # walkable cell, rotating by attempt to avoid oscillating.
            deltas = {"n": (0,-1),"s": (0,1),"e": (1,0),"w": (-1,0),
                      "ne": (1,-1),"nw": (-1,-1),"se": (1,1),"sw": (-1,1)}
            pref = list(deltas.keys())
            # Rotate by recent-oscillation size so repeated forced steps try
            # DIFFERENT directions instead of re-picking the same blocked one.
            off = (n + len(session.get("wedge_recent", []))) % len(pref)
            pref = pref[off:] + pref[:off]
            # Prefer a truly walkable neighbor; fall back to the rotated first.
            picked = next((d for d in pref if _cell(*deltas[d]) in WALK), pref[0])
            action = {"type": "move", "dir": picked, "speed": 120}
            reason = f"(guard) wedged; forcing step {picked}"
    else:
        # 1b) A "continue"/"dismiss"/key press outside a conversation does
        #     nothing useful -> redirect to something productive.
        if (isinstance(action, dict)
                and action.get("type") in ("key", "continue", "dismiss")
                and not state.get("conversation_in_progress")):
            fresh = [n for n in (state.get("nearby") or [])
                     if not n.get("dead") and not exhausted(n.get("name"))]
            if fresh:
                target = min(fresh, key=lambda n: abs(n["dx"]) + abs(n["dy"]))
                action = {"type": "talk", "name": target["name"]}
                reason = f"(guard) no conversation open; talking to {target['name']}"
            else:
                qa, qr = _pursue_focus_quest(state, kb)
                if qa:
                    action, reason = qa, qr
                else:
                    action = _explore_far(state, session, wedged)
                    reason = "(guard) no active quest lead; exploring a new area"
        # 2) Let the model talk to whoever it chose - it can see each NPC's
        #    recorded notes + talk count and decides for itself whether there is
        #    more to learn. We only break a genuine TIGHT LOOP: the same NPC
        #    chosen many turns in a row with nothing else happening (a stuck
        #    model), not merely "talked before".
        if isinstance(action, dict) and action.get("type") == "talk":
            nm = action.get("name", "")
            # Don't try to talk to a SLEEPING NPC - the conversation won't open.
            _sleeping = {n.get("name") for n in (state.get("nearby") or [])
                         if n.get("condition") == "sleeping"}
            if nm and nm in _sleeping:
                session["last_bump"] = (
                    f"{nm} is SLEEPING and cannot be talked to right now. Come "
                    f"back in the daytime, or pursue another goal meanwhile.")
                qa, qr = _pursue_focus_quest(state, kb)
                if qa and not (qa.get("type") == "talk" and qa.get("name") == nm):
                    action, reason = qa, qr
                else:
                    action = _explore_far(state, session, wedged)
                    reason = f"(guard) {nm} is sleeping; doing something else"
                print(f"[{step:03d}] talk-guard: {nm} is sleeping; skipping")
            # Party COMPANIONS (in_party) have mostly static dialogue - once
            # you've spoken to them a couple times there is rarely anything new,
            # yet the model loves to re-interview them (Iolo was talked to 140+
            # times). If the target is a companion we've already talked to,
            # redirect to pursuing a quest lead or exploring somewhere new.
            _party = {n.get("name") for n in (state.get("nearby") or []) if n.get("in_party")}
            if nm in _party and kb.times_talked(nm) >= 2:
                qa, qr = _pursue_focus_quest(state, kb)
                if qa and not (qa.get("type") == "talk" and qa.get("name") in _party):
                    action, reason = qa, qr
                else:
                    # Commit to a STICKY exploration destination for several
                    # turns instead of recomputing a new heading each turn (which
                    # made the avatar oscillate between two tiles while the
                    # companion kept following and re-triggering this guard).
                    _pp = state.get("player") or {}
                    _here = (_pp.get("tx"), _pp.get("ty"))
                    goal = session.get("explore_goal")
                    ttl = session.get("explore_goal_ttl", 0)
                    reached = goal and abs(goal[0]-_here[0]) + abs(goal[1]-_here[1]) <= 3
                    if not goal or ttl <= 0 or reached:
                        far = _explore_far(state, session, wedged)
                        goal = (far.get("tx"), far.get("ty")) if far.get("type") == "goto" else None
                        session["explore_goal"] = goal
                        session["explore_goal_ttl"] = 8
                        action = far
                    else:
                        session["explore_goal_ttl"] = ttl - 1
                        action = {"type": "goto", "tx": goal[0], "ty": goal[1]}
                    reason = f"(guard) {nm} is a companion; travelling to explore (goal {goal})"
                session["last_talk_target"] = nm
            else:
                last_nm = session.get("last_talk_target")
                if nm and nm == last_nm:
                    session["same_talk_streak"] = session.get("same_talk_streak", 0) + 1
                else:
                    session["same_talk_streak"] = 0
                session["last_talk_target"] = nm
                # Only intervene after re-picking the SAME npc 4+ turns straight.
                if nm and session.get("same_talk_streak", 0) >= 4:
                    session["same_talk_streak"] = 0
                    fresh = [n for n in (state.get("nearby") or [])
                             if not n.get("dead") and n.get("name") != nm
                             and not n.get("in_party")
                             and kb.talk_status(n.get("name")) != "exhausted"]
                    if fresh:
                        target = min(fresh, key=lambda n: abs(n["dx"]) + abs(n["dy"]))
                        action = {"type": "talk", "name": target["name"]}
                        reason = f"(guard) stuck re-picking {nm}; trying {target['name']} instead"
                    else:
                        qa, qr = _pursue_focus_quest(state, kb)
                        if qa and not (qa.get("type") == "talk" and qa.get("name") == nm):
                            action, reason = qa, qr
                        else:
                            action = _explore_far(state, session, wedged)
                            reason = f"(guard) stuck re-picking {nm}; exploring instead"
        # 3) Anti-chase / auto-loot when stuck.
        elif (isinstance(action, dict) and action.get("type") == "move"
              and not state.get("conversation_in_progress")):
            pos = (state.get("player") or {}).get("tx"), (state.get("player") or {}).get("ty")
            recent_positions.append(pos)
            if len(recent_positions) > 6:
                recent_positions.pop(0)
            stuck = len(recent_positions) >= 4 and len(set(recent_positions)) <= 2
            fresh = [n for n in (state.get("nearby") or [])
                     if not n.get("dead") and abs(n.get("dx", 99)) <= 4
                     and abs(n.get("dy", 99)) <= 4 and not exhausted(n.get("name"))]
            if stuck and fresh:
                target = min(fresh, key=lambda n: abs(n["dx"]) + abs(n["dy"]))
                action = {"type": "talk", "name": target["name"]}
                reason = f"(guard) stuck near {target['name']}; talking instead of moving"
                recent_positions.clear()
            elif stuck:
                objs = [o for o in (state.get("objects") or [])
                        if abs(o.get("dx", 99)) <= 3 and abs(o.get("dy", 99)) <= 3
                        and not o.get("owned")  # never auto-grab owned property
                        and o.get("name") not in session["picked"]]
                dead_bodies = [n for n in (state.get("nearby") or [])
                               if n.get("dead") and abs(n.get("dx", 99)) <= 2
                               and abs(n.get("dy", 99)) <= 2]
                if dead_bodies and not session.get("searched_body"):
                    action = {"type": "open"}
                    reason = "(guard) stuck near a body; opening it to see contents"
                    session["searched_body"] = True
                    recent_positions.clear()
                elif objs:
                    it = min(objs, key=lambda o: abs(o["dx"]) + abs(o["dy"]))
                    action = {"type": "pickup", "name": it["name"]}
                    reason = f"(guard) stuck near {it['name']}; picking it up"
                    session["picked"].add(it["name"])
                    recent_positions.clear()
                else:
                    d = ["n", "e", "s", "w", "ne", "sw"][step % 6]
                    action = {"type": "move", "dir": d}
                    reason = f"(guard) stuck; exploring {d} for new areas"
                    recent_positions.clear()

    # --- Greet-new-people guard: don't walk/goto/explore PAST someone we have
    #     never talked to. If the model's action is movement (move/goto) or a
    #     wait while a NEW (never-talked) NPC is within a few tiles, redirect to
    #     talking to them first. New people can give quests, clues, items, or
    #     JOIN THE PARTY - too valuable to skip while tunnel-visioning a hinted
    #     goal. General behavior, not tied to any specific puzzle. -------------
    if (not _ng and isinstance(action, dict)
            and action.get("type") in ("move", "goto", "wait", "look")
            and not state.get("conversation_in_progress")
            and not state.get("gump_open")):
        new_npcs = [n for n in (state.get("nearby") or [])
                    if n.get("name") and not n.get("dead")
                    and not n.get("in_party")
                    and abs(n.get("dx", 99)) <= 5 and abs(n.get("dy", 99)) <= 5
                    and kb.talk_status(n.get("name")) == "new"]
        # Don't re-trigger forever on someone we just tried to greet.
        greeted = session.setdefault("greeted", set())
        new_npcs = [n for n in new_npcs if n["name"] not in greeted]
        if new_npcs:
            target = min(new_npcs, key=lambda n: abs(n["dx"]) + abs(n["dy"]))
            greeted.add(target["name"])
            action = {"type": "talk", "name": target["name"]}
            reason = f"(guard) greeting new person '{target['name']}' before moving on"
            print(f"[{step:03d}] greet-guard: talk to new NPC {target['name']}")

    # --- Narrate-but-WAIT guard: the model often writes a paragraph about
    #     moving ("I will head north to the stables") but then emits a bare
    #     {"type":"wait"}, which does nothing - so it narrates progress while
    #     standing still, burning turns (seen live: many consecutive waits with
    #     movement-intent reasoning). A single wait is fine (it may be pausing
    #     for a threat to pass); but 2+ bare waits in a row outside a
    #     conversation/gump/combat means it's idling. Redirect to a real action:
    #     pursue a quest lead, else explore. Legitimate waits (wait_until for
    #     night, combat) are excluded. --------------------------------------
    if (not _ng and isinstance(action, dict) and action.get("type") == "wait"
            and not state.get("conversation_in_progress")
            and not state.get("gump_open")
            and not state.get("in_combat")
            and not action.get("_counted")):   # _counted = a guard-issued wait
        n_wait = session.get("bare_wait_streak", 0) + 1
        session["bare_wait_streak"] = n_wait
        if n_wait >= 2:
            session["bare_wait_streak"] = 0
            qa, qr = _pursue_focus_quest(state, kb)
            if qa:
                action, reason = qa, qr
            else:
                action = _explore_far(state, session, wedged)
                reason = "(guard) narrated but waited repeatedly; acting (explore) instead"
            print(f"[{step:03d}] wait-guard: {n_wait} bare waits -> {action.get('type')}")
    elif isinstance(action, dict) and action.get("type") != "wait":
        session["bare_wait_streak"] = 0   # reset once a real action is taken

    # --- Open/Loot reachability guard: "open" and "loot" act on a body or
    #     container within reach (~few tiles). If the model targets one that is
    #     visible but a few tiles away, walk to it first so the action lands.
    #     Also break the re-loot loop: if we already emptied the spot we're at,
    #     nudge the agent to move on. (search was removed; opening is deliberate
    #     now, so this is much simpler than the old search guard.) -------------
    if (not _ng and isinstance(action, dict) and action.get("type") in ("open", "loot")
            and not state.get("conversation_in_progress")):
        _pp = state.get("player") or {}
        _here = (_pp.get("tx"), _pp.get("ty"))
        # Already looted this spot? Don't re-loot an empty body - move on.
        _looted = session.get("looted_spots", set())
        if any(abs(_here[0]-lx) + abs(_here[1]-ly) <= 2 for (lx, ly) in _looted):
            session["last_bump"] = (
                "You already emptied the container/body here - nothing left to "
                "take. Grab any loose items you can see, or pursue another goal.")
            qa, qr = _pursue_focus_quest(state, kb)
            if qa and qa.get("type") not in ("open", "loot"):
                action, reason = qa, qr
            else:
                action = _explore_far(state, session, wedged)
                reason = "(guard) already emptied here; moving on to explore"
            print(f"[{step:03d}] loot-guard: {_here} already emptied; moving on")
        else:
            # If a target name/tx was given, trust it. Otherwise, if no
            # body/container is adjacent (<=1 tile) but one is visible farther
            # off, walk there first so open/loot hits something.
            _named = action.get("name") or (action.get("tx") is not None)
            _adj = any(abs(o.get("dx", 9)) <= 1 and abs(o.get("dy", 9)) <= 1
                       for o in (state.get("objects") or [])
                       if o.get("body") or o.get("container"))
            _adj = _adj or any(abs(n.get("dx", 9)) <= 1 and abs(n.get("dy", 9)) <= 1
                               for n in (state.get("nearby") or []) if n.get("dead"))
            if not _named and not _adj:
                cands = [(abs(o.get("dx", 99)) + abs(o.get("dy", 99)),
                          _pp.get("tx", 0) + o.get("dx", 0),
                          _pp.get("ty", 0) + o.get("dy", 0), o.get("name", "container"))
                         for o in (state.get("objects") or [])
                         if o.get("body") or o.get("container")]
                cands += [(abs(n.get("dx", 99)) + abs(n.get("dy", 99)),
                           _pp.get("tx", 0) + n.get("dx", 0),
                           _pp.get("ty", 0) + n.get("dy", 0), n.get("name", "body"))
                          for n in (state.get("nearby") or []) if n.get("dead")]
                if cands:
                    cands.sort(key=lambda c: c[0])
                    _, btx, bty, bnm = cands[0]
                    action = {"type": "goto", "tx": btx, "ty": bty}
                    reason = f"(guard) walking to '{bnm}' @({btx},{bty}) before {action.get('type','open')}"
                    print(f"[{step:03d}] loot-guard: goto '{bnm}' before open/loot")
                else:
                    session["last_bump"] = (
                        "There is no container or body within reach to open/loot. "
                        "'open' works on a door, chest, desk, drawer, bag, barrel, "
                        "crate, or body (name it or give its tx,ty). To grab a "
                        "loose item use 'pickup'; to look around use 'look'.")

    # --- Reach-the-item guard: "take"/"pickup" need you within ~1 tile. If the
    #     model targets a VISIBLE item that's farther, walk to its exact tile
    #     first (using the object's own coords), then it can take it next turn.
    #     This fixes "'key' is TOO FAR (7 tiles)" loops where the engine told the
    #     agent to goto the tile but it didn't follow through. General: any item,
    #     any quest. After repeated failures on the same item, give up on it.
    if (not _ng and isinstance(action, dict) and action.get("type") in ("take", "pickup")
            and not state.get("conversation_in_progress")):
        _pn = (action.get("name") or "").lower()
        _pp = state.get("player") or {}
        match = next((o for o in (state.get("objects") or [])
                      if _pn and (o.get("name") or "").lower() == _pn), None)
        _fails = session.get("pickup_fails", {}).get(_pn, 0)
        _dz = (match.get("dz", 0) or 0) if match else 0
        if match and (abs(match.get("dx", 0)) > 1 or abs(match.get("dy", 0)) > 1):
            if _fails >= 3:
                # Tried to reach it several times without success - give up.
                action = _explore_far(state, session, wedged)
                reason = f"(guard) '{_pn}' unreachable after retries; moving on"
            else:
                # Walk to the item's EXACT tile, then take next turn.
                action = {"type": "goto",
                          "tx": _pp.get("tx", 0) + match.get("dx", 0),
                          "ty": _pp.get("ty", 0) + match.get("dy", 0)}
                reason = f"(guard) '{_pn}' is {abs(match.get('dx',0))+abs(match.get('dy',0))} tiles away; walking to it to take it"
                session.setdefault("pickup_fails", {})[_pn] = _fails + 1
                print(f"[{step:03d}] reach-guard: goto '{_pn}' @({action['tx']},{action['ty']}) before take")
        elif match and _dz < 0 and (_pp.get("tz", 0) or 0) > 0:
            # Right x,y but the item is BELOW us (we're on a ledge/wall-top above
            # it, e.g. standing on the wall over a ground-level key). take needs
            # the SAME level - descend to the item's floor first.
            if _fails >= 3:
                action = _explore_far(state, session, wedged)
                reason = f"(guard) '{_pn}' below us, can't reach after retries; moving on"
            else:
                # goto the item's own tile at GROUND (tz 0) - goto is z-aware
                # and walks us down to the item's level (descend tool removed).
                _pp2 = state.get("player") or {}
                action = {"type": "goto",
                          "tx": _pp2.get("tx", 0) + match.get("dx", 0),
                          "ty": _pp2.get("ty", 0) + match.get("dy", 0), "tz": 0}
                reason = f"(guard) '{_pn}' is below you; going down to its tile to take it"
                session.setdefault("pickup_fails", {})[_pn] = _fails + 1
                print(f"[{step:03d}] reach-guard: goto-down to '{_pn}' (dz={_dz}) before take")
        elif match:
            # Adjacent AND same level - clear the fail counter; let take proceed.
            session.setdefault("pickup_fails", {}).pop(_pn, None)
            print(f"[{step:03d}] pickup-guard: stop retrying '{_pn}'")

    # --- Open guard: "open" only works on a real DOOR within a few tiles. If
    #     there is no door nearby, don't waste the turn - explain (and note the
    #     town gate/portcullis is NOT opened this way; it needs the password /
    #     winch). Redirect toward a real nearby door if one exists.
    if (isinstance(action, dict) and action.get("type") == "open"
            and not state.get("conversation_in_progress")):
        _doors = state.get("doors") or []
        # Track consecutive open attempts with no door in view; only intervene
        # after a repeat so we never block a legitimate first attempt.
        if not _doors:
            session["open_fails"] = session.get("open_fails", 0) + 1
        else:
            session["open_fails"] = 0
        if not _ng and not _doors and session.get("open_fails", 0) >= 2:
            session["open_fails"] = 0
            _exit_near = any(o.get("town_exit") for o in (state.get("objects") or []))
            if _exit_near:
                session["last_bump"] = (
                    "There is no ordinary door here. The town GATE/portcullis is "
                    "not opened with 'open' - you need the gate PASSWORD (from the "
                    "Mayor) and it is operated at the gate. Pursue the password.")
            else:
                session["last_bump"] = (
                    "'open' keeps finding no door. Doors show in the 'doors' list "
                    "and as '+'/'/' on the grid. Move next to a door, or 'goto' "
                    "through it (goto opens it for you).")
            action = _explore_far(state, session, wedged)
            reason = "(guard) repeated open with no door; moving on"
            print(f"[{step:03d}] open-guard: repeated no-door open")
        elif _doors:
            # A door IS here. If the agent keeps issuing 'open' from the SAME
            # tile, the door is already open and standing there does nothing -
            # the goal is to pass THROUGH. INFORM it (self-sufficiency: give the
            # fact, let it act) to goto a tile on the far side of the door.
            _pp = state.get("player") or {}
            _here = (_pp.get("tx"), _pp.get("ty"))
            if session.get("last_open_pos") == _here:
                session["open_same"] = session.get("open_same", 0) + 1
            else:
                session["open_same"] = 0
            session["last_open_pos"] = _here
            if session.get("open_same", 0) >= 1:
                # nearest door -> suggest the tile just beyond it as a goto
                _d = min(_doors, key=lambda d: abs(d.get("dx", 9)) + abs(d.get("dy", 9)))
                _bx = _here[0] + 2 * _d.get("dx", 0)
                _by = _here[1] + 2 * _d.get("dy", 0)
                session["last_bump"] = (
                    "The door was already open: 'open' did nothing."
                    + _tip(f" To ENTER, 'goto' a tile on the far SIDE of the door "
                    f"(e.g. goto ({_bx},{_by})); goto walks you through an open or "
                    "closed door. Don't repeat 'open'."))
                print(f"[{step:03d}] open-info: door already open; suggested goto through")

    # --- Wall-aware move guard: never walk into a '#'. ------------------
    # The grid is centered on the avatar (radius 12 -> center [12][12]).
    # A '.' or open door '/' or an item '*' or NPC is walkable; '#' and a
    # closed door '+' are not directly walkable (a closed door needs goto,
    # which opens it). If the model's move heads into a wall, pick the closest
    # walkable direction toward the same heading, else pathfind/turn.
    if not _ng and isinstance(action, dict) and action.get("type") == "move":
        grid = state.get("grid") or ""
        rows = grid.split("\n")
        if len(rows) >= 9 and rows[0] and len(rows[0]) >= 9:
            cx, cy = _grid_center(rows)
            deltas = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0),
                      "ne": (1, -1), "nw": (-1, -1), "se": (1, 1), "sw": (-1, 1)}
            def cell(dx, dy):
                x, y = cx + dx, cy + dy
                if 0 <= y < len(rows) and 0 <= x < len(rows[y]):
                    return rows[y][x]
                return "#"
            def walkable(ch):
                # open, item, npc, companion, body, container, open/closed door,
                # EXIT/STAIRS ('E'), self. Must include 'E' or this guard will
                # redirect a step onto stairs and prevent climbing.
                return ch in ".*&CxbnE/+@"
            d = action.get("dir", "")
            dxy = deltas.get(d)
            if dxy and not walkable(cell(*dxy)):
                # Requested direction is blocked. Try nearby directions in
                # order of similarity to the intended heading.
                order = {
                    "n": ["n","ne","nw","e","w"], "s": ["s","se","sw","e","w"],
                    "e": ["e","ne","se","n","s"], "w": ["w","nw","sw","n","s"],
                    "ne": ["ne","n","e","nw","se"], "nw": ["nw","n","w","ne","sw"],
                    "se": ["se","s","e","sw","ne"], "sw": ["sw","s","w","se","nw"],
                }.get(d, ["n","e","s","w","ne","nw","se","sw"])
                picked = None
                for cand in order:
                    if walkable(cell(*deltas[cand])):
                        picked = cand
                        break
                if picked:
                    action = {"type": "move", "dir": picked}
                    reason = f"(guard) '{d}' hits a wall; moving {picked} instead"
                else:
                    # Fully boxed in locally -> pathfind toward the heading.
                    p = state.get("player") or {}
                    hx, hy = deltas.get(d, (0, -1))
                    action = {"type": "goto", "tx": p.get("tx", 0) + hx * 12,
                              "ty": p.get("ty", 0) + hy * 12}
                    reason = f"(guard) '{d}' blocked; pathfinding around walls"

    # Record the agent's own reply into the dialogue history (so the model
    # remembers what IT said, not just what NPCs said).
    if isinstance(action, dict) and action.get("type") == "answer":
        idx = action.get("index")
        _chosen = None
        if isinstance(idx, int) and 0 <= idx < len(answers):
            _chosen = answers[idx]
            kb.record_my_reply(_chosen)
        elif action.get("text"):
            _chosen = str(action.get("text"))
            kb.record_my_reply(_chosen)
        if _chosen:
            # Log the actual answer TEXT (not the opaque index) to the temporal
            # action log, and stash it so the GUI turn display shows it too.
            kb.record_action(f"answered: \"{_chosen[:60]}\"")
            session["answer_text"] = _chosen

    # --- Anti-THRASH guard: the model can ping-pong between TWO goto goals a
    #     few tiles apart (e.g. "enter stables" <-> "read the sign"), each goto
    #     moving a little then switching, so it never ARRIVES at either. This
    #     bounces across a ~6-10 tile box - too big for the <=3 oscillation
    #     detector, too small to be progress - and uses raw {tx,ty} so the
    #     named-arrival guard misses it. Detect it directly: if recent turns are
    #     dominated by gotos confined to a small bounding box, stop navigating
    #     and COMMIT to investigating right here. -----------------------------
    if (not _ng and isinstance(action, dict) and action.get("type") == "goto"
            and not state.get("conversation_in_progress")):
        _pp = state.get("player") or {}
        _th = session.setdefault("thrash_pos", [])
        _th.append((_pp.get("tx"), _pp.get("ty")))
        del _th[:-10]
        if len(_th) >= 8:
            _xs = [t[0] for t in _th if t[0] is not None]
            _ys = [t[1] for t in _th if t[1] is not None]
            if _xs and max(max(_xs) - min(_xs), max(_ys) - min(_ys)) <= 10:
                # Confined to a small area for 8+ goto turns = thrashing between
                # goals while standing in the place. Commit to a real local
                # action instead of another goto.
                session["thrash_pos"] = []
                _body = next((o for o in (state.get("objects") or [])
                              if (o.get("body") or o.get("container"))
                              and abs(o.get("dx", 99)) + abs(o.get("dy", 99)) <= 3),
                             None)
                if _body and abs(_body.get("dx", 9)) <= 1 and abs(_body.get("dy", 9)) <= 1:
                    action = {"type": "open", "name": _body.get("name", "")}
                    reason = f"(guard) thrashing; opening the {_body.get('name','container')} right here"
                elif _body:
                    action = {"type": "goto",
                              "tx": (state.get("player") or {}).get("tx", 0) + _body.get("dx", 0),
                              "ty": (state.get("player") or {}).get("ty", 0) + _body.get("dy", 0)}
                    reason = f"(guard) thrashing; walking to the {_body.get('name','container')} to open it"
                else:
                    # NOTE: emit a real no-op wait, NOT {"type":"look"} - the
                    # driver's look-handler runs EARLIER in the turn, so a look
                    # set here would fall through to the engine as 'unknown
                    # action type'. Describe the scene ourselves and wait.
                    session["last_look"] = describe_scene(state, kb)
                    kb.record_action("looked around")
                    action = {"type": "wait", "_counted": True}
                    reason = "(guard) thrashing between nearby goals; re-assessing (looked around)"
                    session["last_bump"] = (
                        "You have been walking back and forth between spots a few "
                        "tiles apart without arriving at anything - you ARE in the "
                        "area you keep trying to reach. STOP issuing goto to nearby "
                        "coordinates. Instead: open/take an item or container "
                        "you can SEE, enter a door, or pick ONE distant NEW area "
                        "and commit to it.")
                print(f"[{step:03d}] thrash-guard: bounded goto loop -> {action['type']}")

    # If the model asks to "goto" a named target that isn't visible but IS a
    # remembered place or NPC, resolve it to coordinates from the mental map.
    if (not _ng and isinstance(action, dict) and action.get("type") == "goto"
            and action.get("name") and "tx" not in action):
        nm = action["name"]
        nearby_names = {n.get("name") for n in (state.get("nearby") or [])}
        if nm not in nearby_names:
            pos = kb.place_pos(nm) or kb.npc_last_pos(nm)
            if pos and pos[0] is not None:
                _pp0 = state.get("player") or {}
                _dist = (abs(pos[0] - _pp0.get("tx", 0))
                         + abs(pos[1] - _pp0.get("ty", 0)))
                # ARRIVAL CHECK: if we're already essentially AT the place we
                # keep trying to goto, the model is looping "goto <place>" while
                # standing in it, reading the no-op as "can't reach it" (seen
                # live: at the stables talking to Petre, yet plot says "failing
                # to reach the stables"). Tell it plainly it has ARRIVED so it
                # investigates here (search/enter the building/talk) instead of
                # re-routing to a phantom coordinate.
                if _dist <= 6:
                    session["last_bump"] = (
                        f"You have ARRIVED at '{nm}' - you are standing in it "
                        f"right now (within {_dist} tiles). STOP trying to "
                        f"'goto {nm}'; that is why it feels like a loop. "
                        f"INVESTIGATE here instead: 'open' bodies/containers then 'take' items, "
                        f"go THROUGH a door ('+'/'/') to enter the building, or "
                        f"'talk' to someone present. Update your plot_summary to "
                        f"note you have reached '{nm}'.")
                    # Prefer a productive local action over the no-op goto.
                    _door = next((d for d in (state.get("doors") or [])
                                  if abs(d.get("dx", 99)) + abs(d.get("dy", 99)) <= 5),
                                 None)
                    _cont = next((o for o in (state.get("objects") or [])
                                  if (o.get("body") or o.get("container"))
                                  and abs(o.get("dx", 99)) + abs(o.get("dy", 99)) <= 4),
                                 None)
                    if _cont and abs(_cont.get("dx", 9)) <= 1 and abs(_cont.get("dy", 9)) <= 1:
                        # Adjacent openable -> open it BY NAME (bare open scans
                        # only ~1 tile and was failing).
                        action = {"type": "open", "name": _cont.get("name", "")}
                        reason = f"(guard) arrived at '{nm}'; opening the {_cont.get('name','container')} here"
                    elif _cont:
                        # Openable in view but not adjacent -> walk onto its tile.
                        action = {"type": "goto",
                                  "tx": _pp0.get("tx", 0) + _cont.get("dx", 0),
                                  "ty": _pp0.get("ty", 0) + _cont.get("dy", 0)}
                        reason = f"(guard) arrived at '{nm}'; walking to the {_cont.get('name','container')} to open it"
                    elif _door:
                        action = {"type": "goto",
                                  "tx": _pp0.get("tx", 0) + _door.get("dx", 0),
                                  "ty": _pp0.get("ty", 0) + _door.get("dy", 0)}
                        reason = f"(guard) arrived at '{nm}'; entering through the door"
                    else:
                        # Nothing openable here at all -> do NOT emit a bare
                        # 'open' (it just fails 'nothing to open there'). Mark
                        # this landmark exhausted and move on so we don't loop.
                        session.setdefault("exhausted_landmarks", set()).add(
                            (_pp0.get("tx", 0), _pp0.get("ty", 0)))
                        action = _explore_far(state, session, wedged)
                        reason = f"(guard) arrived at '{nm}'; nothing to open here, exploring on"
                    print(f"[{step:03d}] arrival-guard: already at '{nm}' ({_dist} tiles)")
                # FIXATION BREAKER: if this landmark was already reached and had
                # NOTHING searchable (marked exhausted), stop re-going there -
                # the model loops 'goto stables' forever. Redirect to a NEW area.
                elif (session.get("exhausted_landmarks")
                      and any(abs(pos[0] - ex) + abs(pos[1] - ey) <= 2
                              for (ex, ey) in session.get("exhausted_landmarks"))):
                    session["last_bump"] = (
                        f"'{nm}' is a DEAD END for searching - you already went "
                        "there and there was nothing to search/loot. STOP going "
                        "back. Go to a DIFFERENT building you have NOT entered and "
                        "search inside it. The chest you need is in ANOTHER house.")
                    action = _explore_far(state, session, True)
                    reason = f"(guard) '{nm}' already searched-empty; exploring a NEW building"
                else:
                    action = {"type": "goto", "tx": pos[0], "ty": pos[1]}
                    reason = f"{reason} [mapped '{nm}' -> ({pos[0]},{pos[1]})]"
            else:
                # Before treating the name as unresolvable, try to match it to
                # something VISIBLE right now - the model often gotos an abstract
                # label ("victim", "the body", "chest") that IS in view as a real
                # object/NPC. Fuzzy-match the name (and a few common synonyms)
                # against nearby objects and NPCs; if one matches, route there.
                _pp = state.get("player") or {}
                _nml = nm.lower()
                # GENERIC name resolution (no puzzle-specific synonyms): match
                # the requested name as a substring of a visible object/NPC name.
                # Additionally, if the name refers to a "body"/"corpse", match any
                # object the ENGINE flagged body=true (its own generic flag - not
                # a curated list). This resolves things like "the body", "chest",
                # "guard" to what's actually in view, for ANY quest.
                _body_ref = ("body" in _nml or "corpse" in _nml)
                _cands = []
                for o in (state.get("objects") or []):
                    _on = (o.get("name") or "").lower()
                    if _on and (_nml in _on or (o.get("name","").lower() in _nml)
                                or (_body_ref and o.get("body"))):
                        _cands.append((abs(o.get("dx", 99)) + abs(o.get("dy", 99)),
                                       _pp.get("tx", 0) + o.get("dx", 0),
                                       _pp.get("ty", 0) + o.get("dy", 0), o.get("name")))
                for n2 in (state.get("nearby") or []):
                    _nn = (n2.get("name") or "").lower()
                    if _nn and (_nml in _nn or _nn in _nml):
                        _cands.append((abs(n2.get("dx", 99)) + abs(n2.get("dy", 99)),
                                       _pp.get("tx", 0) + n2.get("dx", 0),
                                       _pp.get("ty", 0) + n2.get("dy", 0), n2.get("name")))
                if _cands:
                    _cands.sort(key=lambda c: c[0])
                    _, _rtx, _rty, _rnm = _cands[0]
                    action = {"type": "goto", "tx": _rtx, "ty": _rty}
                    reason = f"(guard) '{nm}' -> visible '{_rnm}' @({_rtx},{_rty})"
                    print(f"[{step:03d}] goto-resolve: '{nm}' -> visible '{_rnm}'")
                else:
                  # Unresolvable target: it's not visible and not in our mental map
                  # or NPC memory. Don't hand the engine a goto it can't route
                  # (that makes the agent flail). Tell the model it's unknown and
                  # list what IS known so it can pick a real destination or explore.
                  known = kb.places_view(_pp.get("tx", 0), _pp.get("ty", 0), limit=8)
                  names = ", ".join(k["name"] for k in known) or "(none yet)"
                  session["last_bump"] = (
                    f"You tried to goto '{nm}', but that place is not on your map "
                    f"and you can't see it. Known places you CAN goto: {names}. "
                    f"To find a PERSON, enter buildings (goto through doors '+'/'/' "
                    f"and look inside). Pick a KNOWN place or a visible target, or "
                    f"explore a NEW direction - don't repeat goto '{nm}'.")
                  print(f"[{step:03d}] goto unresolved: '{nm}' (known: {names})")
                  # Self-sufficiency: INFORM (bump above) and let the model choose.
                  # Track how often it repeats an unresolvable goto for the SAME
                  # name; escalate the intervention only if it keeps doing it, and
                  # never ping-pong. First time: just 'look' (a no-move examine) so
                  # the model re-decides with the bump. Then try ONE fresh door.
                  # Only after persistent repeats fall back to explore-far.
                  _un = session.setdefault("unresolved_goto", {})
                  _un[nm] = _un.get(nm, 0) + 1
                  _cnt = _un[nm]
                  if _cnt <= 1:
                    # Give the model the info and a no-op examine; it decides next.
                    session["last_look"] = describe_scene(state, kb)
                    action = {"type": "wait"}
                    reason = f"(guard) '{nm}' unknown; informed, letting agent choose"
                  else:
                    # It ignored the info and repeated. Try ONE unvisited door
                    # (buildings hide people/chests), else a single explore step.
                    door = None
                    for d in (state.get("doors") or []):
                        key = (_pp.get("tx", 0) + d.get("dx", 0),
                               _pp.get("ty", 0) + d.get("dy", 0))
                        if key not in session.setdefault("entered_doors", set()):
                            door = (key, d)
                            break
                    if door is not None:
                        (dtx, dty), _d = door
                        session["entered_doors"].add((dtx, dty))
                        action = {"type": "goto", "tx": dtx, "ty": dty}
                        reason = f"(guard) '{nm}' unknown; trying a new door @({dtx},{dty})"
                    else:
                        action = _explore_far(state, session, wedged)
                        reason = f"(guard) '{nm}' unknown; exploring new ground"
                    # reset so we inform again next time rather than looping here
                    if _cnt >= 4:
                        _un[nm] = 0

    # --- Search/goto conflation informer: the agent often WRITES "search bag
    #     for key" but EMITS a goto (it conflates arriving with searching). If
    #     its reasoning mentions search/open/look and there is a searchable
    #     container/body/bag adjacent RIGHT NOW, tell it to use the 'search'
    #     action - arriving is not searching. Inform-only (self-sufficiency);
    #     we do NOT convert the action for it. ---------------------------------
    if (isinstance(action, dict) and action.get("type") == "goto"
            and not state.get("conversation_in_progress")):
        _rl = (reason or "").lower()
        if any(w in _rl for w in ("search", "open", "look inside", "loot")):
            _adj = [o for o in (state.get("objects") or [])
                    if (o.get("body") or "bag" in (o.get("name") or "").lower()
                        or "chest" in (o.get("name") or "").lower()
                        or "barrel" in (o.get("name") or "").lower())
                    and abs(o.get("dx", 9)) <= 1 and abs(o.get("dy", 9)) <= 1]
            if _adj and _ADVICE:
                _nm = _adj[0].get("name", "it")
                session["last_bump"] = (
                    f"You are standing next to the {_nm}. Arriving there is NOT "
                    "opening it. To look inside, emit the 'open' action now "
                    "(not goto). If you already searched it and it was empty, stop "
                    "returning - update your plot_summary and try another lead.")
                print(f"[{step:03d}] conflation-info: adjacent {_nm}; suggested search")

    # --- Emptied-body magnet: the agent sometimes keeps issuing goto toward a
    #     spot it ALREADY searched empty. PRINCIPLE: make the agent self-
    #     sufficient - INFORM it (don't seize its action) so it can decide, and
    #     only override as a last resort if it's truly stuck in an infinite
    #     loop despite being told. We never edit its memory to move it along.
    #
    # --- Already-at-ground guard: the agent repeatedly tries to "descend to
    #     ground level" while it is ALREADY at ground (tz 0), gotoing a stairs
    #     tile at the same elevation. This is a provably-false premise. Inform
    #     it plainly and, after a couple of repeats, redirect to explore so it
    #     stops the loop. (Purely correcting a false belief about a physical
    #     fact - not choosing content for it.)
    # --- Fortress-wall escape LATCH: the descend/ground guards can ping-pong
    #     the avatar around the wall (down->explore->reclimb->down...) because
    #     the wall is right there and the LLM keeps re-targeting it. When we
    #     detect a tight confined loop with heavy descend churn, LATCH a
    #     committed journey to a far ground destination and honor it for several
    #     turns REGARDLESS of the LLM, physically pulling the avatar away from
    #     the wall's pull. This is a last-resort anti-stall, not content steering.
    _cur_tz_now = (state.get("player") or {}).get("tz", 0) or 0
    # (Removed: the escape-latch subsystem was dead code - both arming blocks
    # were `if False and ...` after it was found to churn ~94x/run and worsen
    # the stairs loop. We rely on the action log + quest log + GROUND-LEVEL
    # label + the lighter descend/ground guards instead.)

    _at_ground = _cur_tz_now == 0
    _wants_descend = any(
        w in (reason or "").lower()
        for w in ("descend", "climb down", "go down", "down to ground",
                  "to ground level", "down the stairs", "down from"))
    # DESCEND-GUARD REMOVED: it caused more harm than good (fought the agent's
    # own stair navigation, dragging it tz->0 and causing endless up/down
    # oscillation). The agent now handles elevation itself via move/goto/descend
    # tools. We only leave a gentle FYI if it tries to "descend" while already at
    # ground (a no-op it should stop trying) - but we do NOT force any action.
    if _ADVICE and _at_ground and _wants_descend:
        session["last_bump"] = (
            "FYI: you are already at GROUND level (elevation 0) - there is no "
            "lower level to descend to here. If you want to go UP, step onto the "
            "stairs; the floor you seek may be UPSTAIRS.")

    if (isinstance(action, dict) and action.get("type") == "goto" and "tx" in action
            and not state.get("conversation_in_progress")):
        _tgt = (action.get("tx"), action.get("ty"))
        _empties = [(v.get("tx"), v.get("ty"))
                    for v in (kb.searched_empty or {}).values()
                    if v.get("tx") is not None]
        _to_empty = any(_tgt[0] is not None
                        and abs(_tgt[0] - ex) + abs(_tgt[1] - ey) <= 2
                        for (ex, ey) in _empties)
        # A fresh lootable body or unowned notable loot at the target is a
        # legitimate reason - never interfere with that.
        _worth = any(
            (o.get("body") or (o.get("name") and not o.get("owned")
                               and kb.is_notable_object(o.get("name"))
                               and not o.get("corpse")))
            and _tgt[0] is not None
            and abs((state.get("player") or {}).get("tx", 0) + o.get("dx", 0) - _tgt[0])
                + abs((state.get("player") or {}).get("ty", 0) + o.get("dy", 0) - _tgt[1]) <= 2
            for o in (state.get("objects") or []))
        if _ADVICE and _to_empty and not _worth:
            n = session.get("empty_magnet", 0) + 1
            session["empty_magnet"] = n
            # INFORM every time: give the agent the fact so it can self-correct.
            session["last_bump"] = (
                "Heads up: that destination is a body/spot you ALREADY searched "
                "and found EMPTY (see already_searched_empty). There is nothing "
                "to gain there. If your plot summary still lists it as a goal, "
                "rewrite \"plot_summary\" to drop it and choose a real lead "
                "(a person to ask, a place to explore). Your call.")
            # LAST-RESORT override only if it ignores the info repeatedly (hard
            # loop) - purely to prevent an infinite stall, not to steer content.
            if n >= 4 and not _ng:
                session["empty_magnet"] = 0
                action = _explore_far(state, session, wedged)
                reason = "(guard) stuck looping on an emptied body; forcing explore"
                print(f"[{step:03d}] goto-guard: hard loop on emptied body -> explore")
            else:
                print(f"[{step:03d}] goto-guard: informed about emptied spot (x{n})")
        else:
            session["empty_magnet"] = 0


        _pp = state.get("player") or {}
        here = (_pp.get("tx"), _pp.get("ty"))
        tgt = (action["tx"], action["ty"])
        # Did we move at all since the previous turn?
        moved = here != session.get("prev_pos_for_goto")
        session["prev_pos_for_goto"] = here
        # --- Stairs climb (empirical): a staircase is a RAMP - you climb by
        #     repeatedly MOVING in the ascending direction and tz rises one per
        #     step (verified: walking east across the ramp took tz 0->5 onto the
        #     wall). goto stalls at tz1 and oscillates, so we drive MOVEs. We
        #     learn the ascending direction from feedback: remember our last tz;
        # (Removed: dead stairs-climb assist. It was gated on `_reason_stairs =
        # False` after Exult's own pathfinder was found to climb ramps when goto
        # targets the right elevation - the z-aware goto handles it now.)
        near_here = abs(tgt[0]-here[0]) + abs(tgt[1]-here[1]) <= 1
        last_was_goto = session.get("last_action_type") == "goto"
        if _ng:
            pass
        elif near_here:
            # Target reached. If there's a SEARCHABLE container/body adjacent,
            # SEARCH it (the agent came here to investigate). Else if there's a
            # nearby DOOR, go THROUGH it (the loot is usually INSIDE the
            # building, not at the outdoor landmark tile). Else, mark this spot
            # exhausted and explore a genuinely NEW direction - this breaks the
            # "goto landmark -> already here -> re-goto same landmark" loop that
            # traps the agent OUTSIDE a building it wants to search.
            _sc_obj = state.get("objects") or []
            _adj_cont = next((o for o in _sc_obj
                              if (o.get("container") or o.get("body"))
                              and abs(o.get("dx", 9)) <= 1 and abs(o.get("dy", 9)) <= 1), None)
            _near_door = next((o for o in _sc_obj
                               if "door" in (o.get("name", "").lower())
                               and abs(o.get("dx", 9)) + abs(o.get("dy", 9)) <= 4), None)
            if _adj_cont:
                action = {"type": "open"}
                reason = "(guard) at target with a container here; opening it"
            elif _near_door:
                _pp = state.get("player") or {}
                action = {"type": "goto",
                          "tx": _pp.get("tx", 0) + _near_door.get("dx", 0),
                          "ty": _pp.get("ty", 0) + _near_door.get("dy", 0)}
                reason = "(guard) at landmark; going THROUGH the door to search inside"
            else:
                # Nothing to search AT this landmark - it's a dead end for
                # looting. Remember it so we don't keep re-targeting it, and
                # explore somewhere NEW.
                session.setdefault("exhausted_landmarks", set()).add(tuple(tgt))
                action = _explore_far(state, session, True)
                reason = "(guard) nothing to search at this landmark; exploring a NEW area"
        elif last_was_goto and not moved:
            # The previous goto didn't move us. Drive a reliable MOVE toward the
            # target's compass direction, preferring an open grid cell.
            dx = (1 if tgt[0] > here[0] else -1 if tgt[0] < here[0] else 0)
            dy = (1 if tgt[1] > here[1] else -1 if tgt[1] < here[1] else 0)
            rows = (state.get("grid") or "").split("\n")
            cx, cy = _grid_center(rows)
            def _cell(ddx, ddy):
                x, y = cx + ddx, cy + ddy
                if 0 <= y < len(rows) and 0 <= x < len(rows[y]):
                    return rows[y][x]
                return "#"
            WALK = ".*&C/xbnE+"   # open, item, npc, comp, door, body, container, exit
            name_of = {(0,-1):"n",(0,1):"s",(1,0):"e",(-1,0):"w",
                       (1,-1):"ne",(1,1):"se",(-1,1):"sw",(-1,-1):"nw"}
            # Try the intended diagonal/cardinal toward target, then fall back
            # to any open neighbor rotating by a stall counter.
            n = session.get("goto_stall", 0) + 1
            session["goto_stall"] = n
            cand = [(dx,dy),(dx,0),(0,dy)]
            pick = next((c for c in cand if c != (0,0) and _cell(*c) in WALK), None)
            if pick is None:
                alld = [(0,-1),(1,0),(0,1),(-1,0),(1,-1),(1,1),(-1,1),(-1,-1)]
                opens = [c for c in alld if _cell(*c) in WALK]
                pick = opens[n % len(opens)] if opens else None
            if pick:
                action = {"type": "move", "dir": name_of[pick], "speed": 180}
                reason = f"(guard) goto not moving; stepping {name_of[pick]} toward target"
            else:
                action = _explore_far(state, session, True)
                reason = "(guard) goto stuck; no open step, exploring"
        else:
            session["goto_stall"] = 0

    # --no-guards: the guards above don't run; this is the safety net that
    # sends the model's OWN action even if one slips through. Runs BEFORE the talk
    # dispatch below, which otherwise let guards that turn an action into a
    # talk (greet-new-person, stuck-near-NPC) slip through.
    if _ng and isinstance(_orig_action, dict):
        if (reason or "").startswith("(guard)"):
            print(f"[{step:03d}] no-guards: undid {reason}")
            reason = _orig_reason
        _ot = _orig_action.get("type")
        if _ot in _DRIVER_TOOLS:
            # The driver already handled this tool (its result shows next
            # turn) and turned it into a wait. Restoring the original would
            # send e.g. "local_map" to the game: "unknown action type".
            if _ot == "look" or action.get("type") != "wait":
                action = {"type": "wait", "_counted": True}
                reason = _orig_reason or reason
        elif _ot:
            action = dict(_orig_action)
            reason = _orig_reason or "(raw model action; guards off)"

    # "talk" is a top-level command, not an act() action.
    if isinstance(action, dict) and action.get("type") == "talk":
        tname = action.get("name", "")
        _prev_npc = session.get("current_npc")
        if tname:
            kb.mark_talked(tname)
            session["current_npc"] = tname
            # Remember WHERE we talked to them, so a later "goto <npc>" can
            # navigate BACK instead of failing 'unresolved' and looping. Use the
            # NPC's own tile if it's actually in view; else our tile (we talk to
            # people we're next to). Only records a real, present NPC's spot.
            _ptt = state.get("player") or {}
            _match = next((n for n in (state.get("nearby") or [])
                           if (n.get("name") or "").lower() == tname.lower()), None)
            if _match and _match.get("tx") is not None:
                kb.see_npc(tname, _match.get("tx"), _match.get("ty"))
            elif _match and _ptt.get("tx") is not None:
                kb.see_npc(tname, _ptt.get("tx") + _match.get("dx", 0),
                           _ptt.get("ty") + _match.get("dy", 0))
            # New conversation: reset the dialogue-tree pointer to the top so the
            # first menu is a root, not nested under a prior conversation's topic.
            kb.begin_npc_conversation(tname)
        result = exult.talk(tname)
        # The bridge says "starting" before the game decides whether they'll
        # talk. Someone asleep, badly hurt or busy just barks ("Arghh") and
        # no conversation opens - the model thought it had talked to them.
        if isinstance(result, dict) and result.get("ok"):
            time.sleep(0.6)
            try:
                _st = exult.observe()
            except Exception:
                _st = {}
            if not _st.get("conversation_in_progress"):
                _barks = [a.get("said", "") for a in (_st.get("ambient_speech") or [])
                          if tname and tname.lower() in (a.get("who") or "").lower()]
                result = {"ok": False, "error": (
                    f"{tname or 'They'} didn't talk to you"
                    + (f" - they only said {_barks[0]}" if _barks else "")
                    + "." + _tip(" They may be asleep, badly hurt or busy: try someone "
                                 "else, or come back later."))}
        # No conversation came of it: they are not "talked" to. (A talk that
        # was refused - "you can't see them from out here" - used to leave the
        # townsman marked as already spoken to.)
        if tname and not (isinstance(result, dict) and result.get("ok")):
            kb.unmark_talked(tname)
            # Refused in the middle of another conversation: we are still with
            # the first person (their topics were listed as the second's).
            session["current_npc"] = _prev_npc or tname
    else:
        # If answering a dialogue choice, record which TOPIC branch we took for
        # the current NPC (builds the per-NPC dialogue tree of asked topics).
        if isinstance(action, dict) and action.get("type") == "answer":
            _ans = state.get("answers") or []
            _i = action.get("index")
            if not isinstance(_i, int) and action.get("text"):
                # Answered by TEXT (allowed by the tool): it was never
                # recorded, so every topic stayed "not yet asked" forever.
                _tx = str(action["text"]).strip().lower()
                _i = next((k for k, a in enumerate(_ans)
                           if str(a).strip().lower() == _tx), None)
            if isinstance(_i, int) and 0 <= _i < len(_ans):
                kb.record_npc_choice_taken(session.get("current_npc", "?"), _ans[_i])
                # Remember the subject we just asked about, so the NPC's reply
                # next turn gets filed under this topic in the shared topic KB.
                session["current_topic"] = _ans[_i]
        # SAFETY NET: a driver-only pseudo-action (e.g. "look", which the
        # look-handler EARLIER in the turn normally converts, but a later guard
        # can re-introduce) must never reach the engine as 'unknown action
        # type'. Convert any such leftover to a harmless wait right before
        # dispatch. (Engine-valid types pass through untouched.)
        if isinstance(action, dict) and action.get("type") == "look":
            action = {"type": "wait", "_counted": True}
        # Walk up to it first: open / unlock / search work only on the thing
        # you stand beside, but the agent names something it can SEE ("unlock
        # locked chest", 9 tiles off). A player just double-clicks it and the
        # Avatar walks over. Do the walk, then the action, in this one turn.
        _carried = " ".join(str(c if isinstance(c, str) else (c or {}).get("name", ""))
                            for c in ((state.get("player") or {}).get("carrying") or [])).lower()
        if (isinstance(action, dict) and action.get("name")
                and not state.get("conversation_in_progress")
                and not state.get("ship")       # seated aboard: all in reach
                and (action.get("type") in ("open", "unlock", "search", "read")
                     # "use bed" from 5 tiles away "worked" and did nothing:
                     # a thing in the world (not in your pack) is used from
                     # beside it.
                     or (action.get("type") == "use" and not action.get("on")
                         and str(action["name"]).lower().strip() not in _carried))):
            _wn = str(action["name"]).lower().strip()
            _wp = state.get("player") or {}
            _wc = [o for o in (state.get("objects") or []) + (state.get("doors") or [])
                   if str(o.get("name") or "").strip()
                   and (_wn in str(o.get("name") or "").lower()
                        or str(o.get("name") or "").lower().strip() in _wn)]
            if action.get("tx") is not None and action.get("ty") is not None:
                _wc = [o for o in _wc if (_wp.get("tx", 0) + o.get("dx", 0),
                                          _wp.get("ty", 0) + o.get("dy", 0))
                       == (action["tx"], action["ty"])] or _wc
            if action["type"] == "unlock":
                _wc = [o for o in _wc if "locked" in str(o.get("name") or "").lower()] or _wc
            _wc.sort(key=lambda o: max(abs(o.get("dx", 0)), abs(o.get("dy", 0))))
            _wo = _wc[0] if _wc else None
            if _wo and max(abs(_wo.get("dx", 0)), abs(_wo.get("dy", 0))) > 2:
                _wx, _wy = _wp.get("tx", 0) + _wo["dx"], _wp.get("ty", 0) + _wo["dy"]
                _sx = (_wo["dx"] < 0) - (_wo["dx"] > 0)
                _sy = (_wo["dy"] < 0) - (_wo["dy"] > 0)
                for _nx, _ny in ((_wx + _sx, _wy + _sy), (_wx + _sx, _wy), (_wx, _wy + _sy),
                                 (_wx, _wy), (_wx - _sx, _wy), (_wx, _wy - _sy)):
                    try:
                        _wr = exult.act({"type": "goto", "tx": _nx, "ty": _ny})
                    except Exception:
                        break
                    if isinstance(_wr, dict) and _wr.get("ok"):
                        import time as _wt
                        _lp, _same = None, 0
                        for _ in range(80):
                            _wt.sleep(0.25)
                            try:
                                _ws = exult.observe().get("player") or {}
                            except Exception:
                                break
                            _cp = (_ws.get("tx"), _ws.get("ty"))
                            _same = _same + 1 if _cp == _lp else 0
                            _lp = _cp
                            if _same >= 4:
                                break
                        print(f"[{step:03d}] walked up to '{_wo.get('name')}' at "
                              f"({_wx},{_wy}) before {action['type']}")
                        break
        # Guard-firing stats: if the final reason for this turn is a guard
        # intervention, tally its category for the inspector.
        _gc = _guard_category(reason)
        if _gc:
            kb.record_guard(_gc)
        if isinstance(action, dict) and action.get("type") == "sail":
            result = _sail(exult, action, state, session, step, window)
        else:
            result = exult.act(action)
    if isinstance(action, dict) and action.get("type") == "goto":
        session["wade"] = action.get("wade") or 0
        session["tread"] = action.get("tread") or 0
    # A walk INTO a building that found no path (its door isn't known and
    # the middle of the floor happens to be a wall or a table): try other
    # spots inside it - any one reached means you are in. Seen live: the
    # agent stood outside the Paws shelter and the slaughterhouse with
    # "no path" while the way in was round the side.
    if (isinstance(action, dict) and action.get("type") == "goto"
            and action.get("tx") is not None and isinstance(result, dict)
            and not result.get("ok") and "no path" in str(result.get("error", ""))
            and kb is not None):
        _in = [r for r in getattr(kb, "buildings", {}).values()
               if r["x0"] <= action["tx"] <= r["x1"] and r["y0"] <= action["ty"] <= r["y1"]]
        _bb = min(_in, key=lambda r: (r["x1"] - r["x0"]) * (r["y1"] - r["y0"])) if _in else None
        _pq = state.get("player") or {}
        if _bb and not (_bb["x0"] <= _pq.get("tx", -1) <= _bb["x1"]
                        and _bb["y0"] <= _pq.get("ty", -1) <= _bb["y1"]):
            _pts = [(_bb["x0"] + (_bb["x1"] - _bb["x0"]) * fx // 6,
                     _bb["y0"] + (_bb["y1"] - _bb["y0"]) * fy // 6)
                    for fx in (1, 3, 5, 2, 4) for fy in (1, 3, 5, 2, 4)]
            _pts.sort(key=lambda t: abs(t[0] - _pq.get("tx", 0)) + abs(t[1] - _pq.get("ty", 0)))
            for _pt in _pts:
                try:
                    _r2 = exult.act({"type": "goto", "tx": _pt[0], "ty": _pt[1]})
                except Exception:
                    break
                if isinstance(_r2, dict) and _r2.get("ok"):
                    print(f"[{step:03d}] no path to ({action['tx']},{action['ty']}) in "
                          f"{_bb.get('id')}: walking to ({_pt[0]},{_pt[1]}) inside it instead")
                    action = dict(action, tx=_pt[0], ty=_pt[1])
                    result = _r2
                    break
    # Too far to plan in one go: follow ways walked before, if they lead there.
    if (isinstance(action, dict) and action.get("type") == "goto"
            and action.get("tx") is not None and isinstance(result, dict)
            and not result.get("ok")
            and ("no path" in str(result.get("error", "")) or result.get("swamp"))
            and kb is not None):
        result = _walk_the_trail(exult, kb, state, (action["tx"], action["ty"]),
                                 result, session, step)
    result = _plain_result(result)
    _ok = result.get("ok") if isinstance(result, dict) else None
    # Canonical action type for the post-dispatch outcome tracking below. Assign
    # here so it's always bound regardless of which dispatch branch ran (a
    # missing assignment on the talk/answer path caused UnboundLocalError,
    # crashing every turn before the overlay/stats were written).
    _atype = action.get("type") if isinstance(action, dict) else "?"
    # ARRIVED-TARGET tracking: remember the target of a goto that reported
    # arrived:true, so a repeated goto to the SAME reached target next turn is
    # recognized as a no-op loop and routed to 'look' (redundant-arrival
    # normalizer). Cleared when we do something other than re-arrive/look.
    if _atype == "goto" and isinstance(result, dict) and result.get("ok") \
            and result.get("tx") is not None:
        session["goto_target"] = (result.get("toward_tx", result["tx"]),
                                  result.get("toward_ty", result["ty"]),
                                  action.get("name") or "",
                                  (state.get("player") or {}).get("tz", 0) or 0)
    if _atype == "goto" and isinstance(action, dict):
        # Same destination, over and over, with no progress: the goal is
        # blocked. qwen3.8 spent a full hour (200+ gotos) between a closed
        # town gate and the wall stairs while an open lead sat in its prompt.
        # Say so plainly and point at the leads - its call what to do.
        _pp = state.get("player") or {}
        if isinstance(result, dict) and result.get("tx") is not None:
            _gt = (result.get("toward_tx", result["tx"]), result.get("toward_ty", result["ty"]))
        elif action.get("tx") is not None:
            _gt = (action["tx"], action.get("ty", _pp.get("ty", 0)))
        else:
            _gt = (_pp.get("tx", 0), _pp.get("ty", 0))
        _gh = session.setdefault("goto_hist", [])
        _gh.append(_gt)
        del _gh[:-24]
        if (_ADVICE and len(_gh) >= 20 and (state.get("turns_since_progress") or 0) >= 20
                and step - session.get("blocked_goal_warned", -99) >= 12):
            _xs = sorted(g[0] for g in _gh)
            _ys = sorted(g[1] for g in _gh)
            _cx, _cy = _xs[len(_xs) // 2], _ys[len(_ys) // 2]
            if sum(1 for g in _gh if max(abs(g[0] - _cx), abs(g[1] - _cy)) <= 12) >= 16:
                session["blocked_goal_warned"] = step
                _leads = kb.open_leads(5)
                session["last_bump"] = (
                    f"For your last {len(_gh)} moves you've been trying to get "
                    f"somewhere around ({_cx},{_cy}) and nothing has changed. That "
                    "goal isn't working right now: the way is likely blocked (a "
                    "closed gate, a locked door) or you need something first. Set "
                    "it aside and do something else - "
                    + ("follow a lead: " + "; ".join(_leads) if _leads else
                       "talk to people you haven't met, or explore elsewhere") + ".")
                print(f"[{step:03d}] blocked-goal: {len(_gh)} gotos near ({_cx},{_cy})")
                _offer_screenshot(session, args, step, "you keep heading for the same spot")
    if (_atype in ("open", "unlock") and isinstance(result, dict) and result.get("ok")):
        _what = str(result.get("target") or action.get("name") or "")
        if _atype == "unlock":
            # The engine's unlock targets the nearest locked thing; name it
            # from what's in view if the result doesn't.
            _what = _what or next((o.get("name") for o in (state.get("objects") or [])
                                   if "locked" in (o.get("name") or "").lower()), "chest")
            _what = "unlocked " + _what
        kb.note_opened(_what or "container")
    if (_atype == "goto" and isinstance(result, dict) and result.get("arrived")
            and action.get("name")):
        # Walking up to a visible thing is how the model tries to look at it
        # ("go to the victim to examine it"); goto alone teaches nothing, so
        # hand over the close look right away.
        _ex = _examine_view(state, action["name"], exult)
        if _ex.get("found"):
            _ex.pop("from_you", None)   # state is from before the walk
            _hand_examine(session, kb, _ex, step)
    if _atype == "goto" and isinstance(result, dict) and result.get("arrived"):
        _atgt = action.get("name") or f"({action.get('tx')},{action.get('ty')})"
        session["last_goto_arrived_target"] = str(_atgt)
    elif _atype not in ("goto", "look"):
        session.pop("last_goto_arrived_target", None)
        session.pop("looked_at_target", None)
    # DESCEND outcome tracking: if the engine reports no REACHABLE way down from
    # this spot, remember it so the guard walks to a different platform edge and
    # retries, instead of the wedge guard thrashing in place (fortress-gateway
    # trap). Clear the counter on a successful descent.
    if _atype == "descend":
        if isinstance(result, dict) and result.get("ok") and not result.get("already_ground"):
            session["descend_fail"] = 0
        elif isinstance(result, dict) and result.get("ok") is False:
            session["descend_fail"] = session.get("descend_fail", 0) + 1
    # Skip if this was a memory/info tool (recall/quests/map/look/annotate) that
    # was already recorded under its real name before being converted to a wait.
    if not (isinstance(action, dict) and action.get("_counted")):
        kb.record_tool(_atype, _ok)
        # DURABLE lifetime tally of physical-investigation actions (survives
        # runs) so the agent can see whether it ever actually searches the world
        # vs only talking. Only count genuine (ok) engine actions.
        if _ok is not False and _atype in (
                "loot", "pickup", "take", "open", "read", "talk",
                "close", "equip", "unequip", "drop", "attack", "combat",
                "unlock", "use_key", "use", "give"):
            kb.record_activity(_atype)
    session["last_action_type"] = _atype
    # Blocked-move / unreachable-target breaker: a move that comes back
    # blocked:true (e.g. stairs that can't be climbed from this angle) means the
    # avatar physically can't go there. If this keeps happening, ABANDON the
    # target: record a strong bump telling the agent this route is impassable,
    # and force a committed explore AWAY so it stops wasting turns and pursues
    # its goal another way (the target NPC/place may be reachable elsewhere).
    if _atype == "move" and isinstance(result, dict) and result.get("blocked"):
        session["blocked_moves"] = session.get("blocked_moves", 0) + 1
    elif _atype == "move" and isinstance(result, dict) and not result.get("blocked"):
        session["blocked_moves"] = 0
    if session.get("blocked_moves", 0) >= 3:
        session["blocked_moves"] = 0
        if _ADVICE:
          session["last_bump"] = (
            "That route is IMPASSABLE - your last several steps were blocked "
            "(e.g. stairs you cannot climb from this side, or a wall). Stop "
            "trying to go that exact way. Pick a DIFFERENT approach or a "
            "different objective; the person/place you want is reachable by "
            "another route or will come to you. Walk away and try elsewhere.")
        # Overwrite the just-executed (blocked) action's follow-up by nudging
        # exploration next turn via a flag the top-of-turn logic can honor.
        session["force_explore_next"] = True
        print(f"[{step:03d}] blocked-breaker: route impassable; abandon target")
    if isinstance(result, dict) and result.get("famished"):
        session["last_bump"] = (f"You stopped waiting at {result.get('hour')}h: VERY HUNGRY: "
                                f"{result['famished']}. Eat first (use a food, \"on\" = who).")
    # Track FAILED pickups so we don't retry the same un-takeable item over and
    # over (tongs x4 etc). Key by item name; after a couple of failures, tell
    # the agent to stop trying that item.
    if _atype == "pickup" and isinstance(result, dict):
        _pname = (action.get("name") or "").lower()
        fails = session.setdefault("pickup_fails", {})
        if result.get("ok") is False and _pname:
            fails[_pname] = fails.get(_pname, 0) + 1
            session["last_bump"] = (
                f"You could not pick up '{action.get('name')}' ({result.get('error','no reason')})."
                + _tip(" It may be OUT OF REACH (walk adjacent first), OWNED (do not steal), "
                "or not takeable. Do NOT keep retrying it - move on or approach it first."))
        elif result.get("ok") and _pname:
            fails.pop(_pname, None)
    if window.available:
        _disp = dict(action) if isinstance(action, dict) else action
        # Show the chosen ANSWER TEXT instead of the opaque index.
        if isinstance(_disp, dict) and _disp.get("type") == "answer" and session.get("answer_text"):
            _disp = {"type": "answer", "chose": session["answer_text"]}
        # Short, human result for the turn-log table (not the full JSON).
        _shortres = ""
        if isinstance(result, dict):
            if result.get("error"):
                _shortres = "blocked: " + str(result["error"])[:40]
            elif result.get("looted"):
                _shortres = "looted " + str(result["looted"])[:30]
            elif result.get("item"):
                _shortres = "got " + str(result["item"])[:24]
            elif result.get("did"):
                _shortres = "ok" if result.get("ok", True) else "failed"
        window.set_action({"action": _action_phrase(_disp), "result": _shortres})
        session.pop("answer_text", None)
    if (isinstance(action, dict) and action.get("type") == "move"
            and isinstance(result, dict) and result.get("blocked")):
        d = action.get("dir", "")
        session["last_bump"] = f"Your last move {d} was BLOCKED - something (a wall/obstacle) is that way." + _tip(" Try a different direction or use goto to route around it.")
        kb.record_action(f"bumped a wall moving {d}")
    elif (isinstance(action, dict) and action.get("type") == "move"
            and isinstance(result, dict) and result.get("walking") is False):
        # The engine found no way to that tile at all (water, a drop, people
        # standing in the only way): the move did nothing. It used to read as
        # a plain "ok" with no word that we had not moved.
        d = action.get("dir", "") or f"to ({result.get('tx')},{result.get('ty')})"
        session["last_bump"] = (f"Your last move {d} went NOWHERE: there is no way to stand "
                                "there from here (water, a drop, or someone in the only way).")
        kb.record_action(f"could not move {d}")
    elif isinstance(result, dict) and result.get("ok") is False and result.get("error"):
        # Any failed action: show the game's own error next turn. Without this
        # a failed goto/move only logged "no progress", so the model never saw
        # "not on your map" or "the NPC is still speaking - reply continue"
        # and repeated the same action for dozens of turns.
        _at = action.get("type") if isinstance(action, dict) else "action"
        session["last_bump"] = f"Your last action ({_at}) FAILED: {result['error']}"
        if _at == "goto" and isinstance(action, dict):
            # Can't walk to it - but if it's in view you can still look at it
            # from here (the victim's corpse: "nothing inside to open"), which
            # is usually what the walk was for.
            _gn = action.get("name")
            if not _gn and action.get("tx") is not None:
                _pp = state.get("player") or {}
                _gn = next((o.get("name") for o in (state.get("objects") or [])
                            if _pp.get("tx", 0) + o.get("dx", 99) == action["tx"]
                            and _pp.get("ty", 0) + o.get("dy", 99) == action["ty"]), None)
            if _gn:
                _ex = _examine_view(state, _gn, exult)
                if _ex.get("found"):
                    _hand_examine(session, kb, _ex, step)
                    session["last_bump"] += (" You can still see it from here - a "
                                             "close look is under \"examined\".")
        _lp = kb.npc_last_pos(action.get("name", "")) if _at == "talk" else None
        _pq = state.get("player") or {}
        _far = (_lp and max(abs(_lp[0] - _pq.get("tx", 0)),
                            abs(_lp[1] - _pq.get("ty", 0))) > 20)
        if _at == "talk" and "not near enough" in result["error"] and _far:
            # Just out of talking range, not gone: say where they were.
            session["last_bump"] += (
                f" {action.get('name')} was last seen at ({_lp[0]},{_lp[1]}), "
                f"{_compass(_lp[0] - _pq.get('tx', 0), _lp[1] - _pq.get('ty', 0))} "
                "tiles from you" + _tip(" - goto them first, then talk") + ".")
        elif (_at == "talk" and "not near enough" in result["error"]
                and kb.forget_npc_pos(action.get("name", ""))):
            # Their remembered spot is stale; without this the model walked
            # back to the Mayor's old spot 25+ times.
            session["last_bump"] += (
                f" You no longer know where {action.get('name')} is: their "
                "old spot is forgotten." + _tip(" Ask someone where they are, or look "
                "for them at home, at work or at the inn."))
            print(f"[{step:03d}] forgot stale last-seen spot for {action.get('name')}")
        if (_at == "goto" and "no path" in result["error"]
                and "[explore" in (reason or "") and action.get("tx") is not None):
            # An explore target that can't be reached (beyond a wall, over
            # water) stayed "unexplored" and was picked again and again - ~200
            # turns of "no path". Count it as explored so explore moves on.
            kb.record_visit(action["tx"], action["ty"])
            for _b in getattr(kb, "buildings", {}).values():
                if (action["tx"], action["ty"]) == tuple(kb.building_target(
                        _b, (state.get("player") or {}).get("tx", 0),
                        (state.get("player") or {}).get("ty", 0))):
                    _b["explore_failed"] = True
            session["last_bump"] += (" That unexplored spot can't be reached."
                                     + _tip(" Explore again to try somewhere else."))
        if "no path" in result["error"]:
            session["no_path_run"] = session.get("no_path_run", 0) + 1
            if session["no_path_run"] >= 2:
                _offer_screenshot(session, args, step, "your walks keep finding no path")
        else:
            session["no_path_run"] = 0
        if "not on your map" in result["error"]:
            # Count tries per name: "goto Chantu" failed 61 times in one hour.
            _nm = str(action.get("name") or "").lower()
            _uc = session.setdefault("unmapped_goto", {})
            _uc[_nm] = _uc.get(_nm, 0) + 1
            if _uc[_nm] >= 3:
                _offer_screenshot(session, args, step, f"you can't find '{_nm}'")
                session["last_bump"] += _tip(
                    f" This is attempt #{_uc[_nm]} at goto '{_nm}' - it CANNOT "
                    "work until you have actually seen them/it. Stop retrying; "
                    "go look (explore, or walk into buildings you haven't "
                    "entered) or do something else.")
            session["last_bump"] += _tip(
                " If you've only HEARD of the place, use explore (e.g. "
                "{\"type\":\"explore\",\"dir\":\"w\"}) to search unexplored "
                "ground for it, or ask someone where it is.")
        if result["error"] == "no active conversation":
            # The model says bye, then tries to "ask" a typed question.
            _who = session.get("current_npc") or "them"
            session["last_bump"] += (
                ". No conversation is open, so answer/continue do nothing."
                + _tip(" Conversations here are menus - you can't type your own "
                f"question. To ask {_who} something, talk to them again "
                f"({{\"type\":\"talk\",\"name\":\"{_who}\"}}) and pick one of "
                "the topics they offer."))

    # Log meaningful actions (not routine moves/waits) to the short action
    # history so the agent can avoid repeating itself. Record the OUTCOME, not
    # just the action - a bare list of gotos taught the model nothing (it kept
    # re-searching the same empty body because it never recorded "empty"). Skip
    # routine goto/move so meaningful events (searches, talks, findings) aren't
    # crowded out.
    atype = action.get("type") if isinstance(action, dict) else None
    _ok = result.get("ok") if isinstance(result, dict) else None
    if atype in ("talk", "open", "pickup", "search", "combat", "take", "read",
                 "equip", "unequip", "drop", "use", "unlock", "attack", "give"):
        p0 = state.get("player") or {}
        detail = action.get("name") or action.get("dir") or ""
        outcome = ""
        if atype == "open":
            if _ok:
                _kind = result.get("kind") if isinstance(result, dict) else None
                if _kind == "door" and result.get("already_open"):
                    outcome = (" -> that door was ALREADY open (nothing changed)"
                               + _tip(" - walk through it"))
                elif _kind == "door":
                    outcome = " -> opened the door"
                else:
                    _contents = result.get("contents") if isinstance(result, dict) else None
                    _cn = result.get("count") if isinstance(result, dict) else None
                    _mark_opened_containers(state, kb)
                    if _cn:
                        outcome = f" -> opened; inside: {', '.join(_contents)}"
                    else:
                        outcome = " -> opened; EMPTY (nothing inside)"
                        pp = state.get("player") or {}
                        kb.mark_searched_empty(pp.get("tx", 0), pp.get("ty", 0),
                                               action.get("name") or "container")
            else:
                _e = result.get("error", "") if isinstance(result, dict) else ""
                outcome = f" -> could not open: {_e}" if _e else " -> nothing to open here"
                _why = _explain_open_failure(state, action)
                if _why:
                    outcome += f" ({_why})"
                    session["last_bump"] = (session.get("last_bump", "") + f" ({_why})").strip()
        elif atype == "loot":
            if _ok:
                looted_str = result.get("looted") if isinstance(result, dict) else None
                took_n = result.get("count") if isinstance(result, dict) else None
                _left = result.get("left") if isinstance(result, dict) else None
                is_empty = result.get("empty") if isinstance(result, dict) else None
                if _left:
                    outcome = (f" -> looted {looted_str or 'nothing'}; LEFT BEHIND: {_left}"
                               f" ({result.get('why_left')})")
                    session["last_bump"] = (f"LEFT BEHIND in it: {_left} ({result.get('why_left')}). "
                                            '"to": "<companion>" puts things into another pack.')
                elif took_n:
                    outcome = f" -> LOOTED ALL: {looted_str} ({took_n})"
                    pp = state.get("player") or {}
                    session.setdefault("looted_spots", set()).add(
                        (pp.get("tx", 0), pp.get("ty", 0)))
                elif is_empty or not looted_str:
                    outcome = " -> EMPTY (nothing to take)"
                    pp = state.get("player") or {}
                    kb.mark_searched_empty(pp.get("tx", 0), pp.get("ty", 0),
                                           action.get("name") or "container")
                else:
                    outcome = f" -> LOOTED ALL: {looted_str}"
            else:
                _e = result.get("error", "") if isinstance(result, dict) else ""
                outcome = f" -> could not loot: {_e}" if _e else " -> nothing to loot here"
        elif atype in ("pickup", "take"):
            if _ok:
                outcome = f" -> got {result.get('item')}"
                # THEFT signal from the engine: the item was someone's property.
                # Surface it prominently so the agent can weigh the consequence
                # (angered owners/guards; possible quest/nav item). We do NOT
                # block or undo it - the agent owns the decision.
                if isinstance(result, dict) and result.get("stolen"):
                    outcome += " (STOLEN - owned property!)"
                    _w = result.get("warning") or (
                        "That item was someone's property - taking it is theft.")
                    session["last_bump"] = _w
            else:
                _err = result.get("error", "") if isinstance(result, dict) else ""
                outcome = f" -> could not take: {_err}" if _err else " -> could not take"
                # If the item is just TOO FAR, surface the guidance prominently
                # so the agent walks over on its own (no auto-nav puppeteering).
                if _err and "too far" in _err.lower():
                    session["last_bump"] = _err
        elif atype == "equip":
            outcome = (f" -> equipped {result.get('item') or action.get('name')}"
                       if _ok else " -> could not equip")
        elif atype == "unequip":
            outcome = (f" -> removed {result.get('item') or action.get('name')}"
                       if _ok else " -> could not unequip")
        elif atype == "drop":
            outcome = (f" -> dropped {result.get('item') or action.get('name')}"
                       if _ok else " -> could not drop")
        elif atype == "talk":
            outcome = " (conversed)" if _ok else " -> could not talk"
        elif atype == "use":
            if (_ok and result.get("tx") is not None
                    and any(w in str(result.get("object")).lower() for w in ("stair", "ladder", "trapdoor"))):
                _p0 = state.get("player") or {}
                session["climbed"] = (_p0.get("tx", 0), _p0.get("ty", 0), _p0.get("tz", 0) or 0,
                                      result["tx"], result["ty"])
            if _ok:
                outcome = f" -> used {result.get('object', detail)}"
                # "use cup" x12, then "use garbage": using a non-food item
                # "succeeds" (its usecode runs), so the starving model never
                # learned it hadn't eaten. Check the food level.
                _f0 = (state.get("player") or {}).get("food")
                _eating = any(w in (reason or "").lower()
                              for w in ("eat", "food", "starv", "hungry"))
                # Feeding a companion fills THEIR food, not ours. Judging it by
                # our own level said "it isn't food" after Spark ate the beef.
                _on = str(action.get("on") or "").lower().strip()
                _eater = next((str(m.get("name")) for m in (state.get("party_members") or [])
                               if _on and _on in str(m.get("name") or "").lower()), None)

                def _food_of(_st):
                    if _eater is None:
                        return (_st.get("player") or {}).get("food")
                    return next((m.get("food") for m in (_st.get("party_members") or [])
                                 if str(m.get("name")) == _eater), None)
                _f0 = _food_of(state)
                # A torch burns only in a hand: with both full, "use torch"
                # ran and said ok, yet it stayed dark in the pack (seen live).
                if "torch" in str(result.get("object") or "").lower() and not action.get("on"):
                    time.sleep(0.5)
                    try:
                        _wt = ((exult.observe().get("player") or {}).get("worn") or {})
                    except Exception:
                        _wt = None
                    if _wt is not None and not any("torch" in str(v).lower() for v in _wt.values()):
                        _hands = ", ".join(str(_wt[k]) for k in ("weapon", "otherhand") if _wt.get(k))
                        outcome += (" - but it gives NO light: a torch burns only in a hand, and it is"
                                    " still in your pack" + (f" (your hands hold {_hands})" if _hands else ""))
                        session["last_bump"] = outcome.strip(" ->")
                    _f0 = None
                # A bed: "ok" only says the game took it. Watch a moment for
                # sleep, or for the Avatar saying the bed can't be reached
                # (a bed in a locked cell answered ok, and nobody slept).
                if "bed" in str(result.get("object") or "").lower().split():
                    _seen = {h.get("seq") for h in (state.get("heard") or [])}
                    _how = ""
                    for _i in range(16):
                        time.sleep(0.5)
                        try:
                            _sb = exult.observe()
                        except Exception:
                            break
                        if "asleep" in json.dumps((_sb.get("player") or {})):
                            _how = " - you lie down and sleep"
                            break
                        _said = [h for h in (_sb.get("heard") or [])
                                 if h.get("seq") not in _seen and "cannot get to that bed" in str(h.get("said"))]
                        if _said:
                            _how = " - but you CANNOT get to that bed: no way there; nobody sleeps"
                            break
                    outcome += _how or " - but you are not asleep yet"
                    if "CANNOT" in _how:
                        session["last_bump"] = outcome.strip(" ->")
                    _f0 = None
                if "potion" in str(result.get("object") or "").lower():
                    # A potion is drunk for what it does, not to fill anybody.
                    try:
                        _st1 = exult.observe()
                    except Exception:
                        _st1 = state
                    def _hp_of(_st):
                        return next((m.get("hp") for m in
                                     [dict(_st.get("player") or {}, name=None)]
                                     + (_st.get("party_members") or [])
                                     if m.get("name") == _eater), None)
                    if _hp_of(_st1) != _hp_of(state):
                        outcome += (f" ({_eater or 'your'} health"
                                    f" {_hp_of(state)}->{_hp_of(_st1)})")
                    _f0 = None
                elif _eater is not None:
                    _eating = any(w in str(result.get("object") or "").lower()
                                  for w in _FOOD_WORDS)
                if _eating and _f0 is not None:
                    try:
                        _f1 = _food_of(exult.observe())
                    except Exception:
                        _f1 = None
                    if _eater is not None:
                        if _f1 is not None and _f1 > _f0:
                            outcome += f" (fed {_eater}, food {_f0}->{_f1})"
                        elif _f1 is not None:
                            outcome += f" ({_eater}'s food did not go up)"
                    elif _f1 is not None and _f1 <= _f0:
                        outcome += " (did NOT feed you)"
                        session["last_bump"] = (
                            f"Using the {result.get('object', detail)} did NOT feed "
                            f"you (food still {_f1})."
                            + _tip(" It isn't food. Eat real food "
                            "from your pack (bread, apple, meat, fish...). If you "
                            "have none, buy some where food is sold (an inn, tavern "
                            "or market) or find some."))
                # Something from the pack that is used up when it works (food,
                # a potion): if it is still there and nothing else changed,
                # say so. "use beef" straight after waking did nothing, and
                # read as a meal eaten.
                _un = str(result.get("object") or action.get("name") or "").lower().strip()
                _c0 = [str(c if isinstance(c, str) else (c or {}).get("name", "")).lower()
                       for c in ((state.get("player") or {}).get("carrying") or [])]
                if (_un and any(_un in c for c in _c0) and not action.get("on")
                        and "(did NOT feed you)" not in outcome
                        and any(w in _un for w in _FOOD_WORDS)):
                    try:
                        _pa = exult.observe().get("player") or {}
                    except Exception:
                        _pa = {}
                    _c1 = [str(c if isinstance(c, str) else (c or {}).get("name", "")).lower()
                           for c in (_pa.get("carrying") or [])]
                    if _pa and sorted(_c1) == sorted(_c0) and _pa.get("food") == _f0:
                        outcome += " (NOTHING HAPPENED - it is still in your pack)"
                        session["last_bump"] = (
                            f"Using the {_un} did nothing: it is still in your pack "
                            f"and your food level is unchanged ({_f0})."
                            + _tip(" Try it again."))
                if _is_switch(result.get("object")):
                    _moved = ""
                    for _ in range(5):      # a gate takes its time to rise
                        time.sleep(1)
                        try:
                            _moved = _what_moved(state, exult.observe())
                        except Exception:
                            break
                        if _moved:
                            break
                    outcome += (f" -> {_moved}" if _moved else
                                " -> nothing in view moved; it may work something out of sight")
                    session["last_bump"] = (f"You used the {result.get('object')}: "
                                            + outcome.split(" -> ", 2)[-1] + ".")
                # A lockpick: "used lockpick" said nothing of whether the lock
                # gave. Three picks broke on one chest, each reported as plain
                # success. Look at the thing again and say what happened.
                if "lockpick" in str(action.get("name") or "").lower():
                    def _picks(_st):
                        _n = [re.match(r"(\d*) ?lockpick", str(n if isinstance(n, str) else
                                                              (n or {}).get("name", "")).lower())
                              for n in ((_st.get("player") or {}).get("carrying") or [])]
                        return sum(int(m.group(1) or 1) for m in _n if m)
                    time.sleep(1.5)     # it is tried before our eyes
                    try:
                        _ls = exult.observe()
                    except Exception:
                        _ls = {}
                    _still = [o for o in (_ls.get("objects") or []) + (_ls.get("doors") or [])
                              if ("locked" in str(o.get("name") or "").lower()
                                  or o.get("lock_holds"))
                              and max(abs(o.get("dx", 9)), abs(o.get("dy", 9))) <= 3]
                    _left = _picks(_ls)
                    if _still and _left >= _picks(state):
                        outcome = f" -> no use: no lockpick opens this {_still[0].get('name')}"
                        session["last_bump"] = (
                            f"The {_still[0].get('name')} is STILL LOCKED and your pick is whole: "
                            "this lock is not one that can be picked. It wants its key.")
                    elif _still:
                        outcome = (" -> the lockpick BROKE; the "
                                   f"{_still[0].get('name')} is STILL LOCKED")
                        session["last_bump"] = (
                            "The lockpick broke and the lock did not open (picking "
                            "is chancy, and each failed try costs a pick)."
                            + _tip((" You have more picks to try again, or" if _left else
                               " You have no lockpicks left:")
                            + " look for the key that fits, or leave it."))
                    else:
                        outcome = " -> the lockpick worked: it is UNLOCKED now" + _tip(" - 'open' it")
            else:
                _e = result.get("error", "") if isinstance(result, dict) else ""
                outcome = f" -> could not use: {_e}" if _e else " -> could not use"
                if _e and "too far" in _e.lower():
                    session["last_bump"] = _e
        elif atype == "cast":
            _r = result if isinstance(result, dict) else {}
            outcome = (f" -> cast {_r.get('spell')}" + (f" on {_r['on']}" if _r.get("on") else "")
                       + f", {_r.get('mana_left')} mana left" if _ok
                       else f" -> could not cast: {_r.get('error', '')}")
            if not _ok:
                session["last_bump"] = _r.get("error")
        elif atype == "unlock":
            if _ok:
                outcome = " -> UNLOCKED it"
            else:
                _e = result.get("error", "") if isinstance(result, dict) else ""
                outcome = f" -> could not unlock: {_e}" if _e else " -> could not unlock"
                if _e:
                    session["last_bump"] = _e
        elif atype == "attack":
            outcome = (f" -> attacking {result.get('target', detail)}"
                       if _ok else f" -> {result.get('error') or 'no target to attack'}"
                       if isinstance(result, dict) else " -> no target to attack")
        elif atype == "give":
            if _ok:
                outcome = f" -> gave {result.get('item', '')} to {result.get('to', '')}"
            else:
                _e = result.get("error", "") if isinstance(result, dict) else ""
                outcome = f" -> could not give: {_e}" if _e else " -> could not give"
                if _e:
                    session["last_bump"] = _e
        elif atype == "read":
            if _ok:
                _txt = (result.get("text") or "").strip() if isinstance(result, dict) else ""
                _tgt = result.get("target", "sign") if isinstance(result, dict) else "sign"
                if _txt:
                    outcome = f" -> reads: \"{_txt[:120]}\""
                    # Durable: record the sign's text as an observation and show
                    # it to the model this turn via last_look.
                    _pr = state.get("player") or {}
                    kb.note_read(f'{_tgt} reads: "{_txt}"', (_pr.get("tx"), _pr.get("ty")))
                    session["last_look"] = f'The {_tgt} reads: "{_txt}"'
                    # A sign names the building it hangs on: far better than
                    # guessing "tavern/inn" from the furniture.
                    _kind = next((k for k in ("sign", "plaque") if k in str(_tgt).lower()), None)
                    # ...but a street sign ("Lord British Lane") names the street.
                    _street = any(w in _txt.lower().replace("/", " ").split()
                                  for w in ("lane", "street", "road", "way", "avenue",
                                            "row", "path", "north", "south", "east", "west"))
                    if _kind and len(_txt) <= 40 and not _street:
                        # Measured from the SIGN, and only one hanging on the
                        # building itself: the road sign "Britain" on its post
                        # would otherwise rename the nearest house.
                        try:
                            _sn = exult.observe()
                        except Exception:
                            _sn = state
                        _pq = _sn.get("player") or {}
                        _sg = sorted((o for o in (_sn.get("objects") or [])
                                      if _kind in str(o.get("name") or "").lower()),
                                     key=lambda o: abs(o.get("dx", 0)) + abs(o.get("dy", 0)))
                        _qx = _pq.get("tx", 0) + (_sg[0].get("dx", 0) if _sg else 0)
                        _qy = _pq.get("ty", 0) + (_sg[0].get("dy", 0) if _sg else 0)
                        def _bd(r):
                            return max(abs(min(max(_qx, r["x0"]), r["x1"]) - _qx),
                                       abs(min(max(_qy, r["y0"]), r["y1"]) - _qy))
                        def _edge(r):   # how deep inside the outline (0 = on a wall)
                            return min(_qx - r["x0"], r["x1"] - _qx, _qy - r["y0"], r["y1"] - _qy)
                        # A plaque names the building only from its outer wall
                        # by the door ("The Music Hall"); the ones deep inside
                        # label exhibits.
                        _near = [r for r in getattr(kb, "buildings", {}).values()
                                 if _bd(r) <= 3 and not kb.is_not_a_building(r)
                                 and (_kind == "sign" or _bd(r) > 0 or _edge(r) <= 1)]
                        for r in _near:
                            if _bd(r) == min(_bd(x) for x in _near):
                                r["sign"] = " ".join(_txt.replace("/", " ").split()).title()
                elif isinstance(result, dict) and result.get("interrupted"):
                    outcome = " -> someone speaks up as you read"
                else:
                    outcome = " -> nothing is written on it"
                    session["last_look"] = f'Nothing is written on the {_tgt}.'
            else:
                outcome = " -> nothing to read here"
        kb.record_action(f"{atype} {detail}".strip()
                         + f" @({p0.get('tx')},{p0.get('ty')})" + outcome,
                         reason=reason)
    elif atype in ("goto", "move"):
        # Log movement too, but COLLAPSED per target so a movement LOOP shows as
        # a single counted line (e.g. 'move toward stairs x22 (NO progress)')
        # rather than flooding the log. Target = the goto name/coords or move dir;
        # 'progressed' = whether the avatar actually changed tile.
        _p1 = state.get("player") or {}
        _tgt = (action.get("name")
                or (f"({action.get('tx')},{action.get('ty')})" if "tx" in action else None)
                or action.get("dir") or "somewhere")
        _movedok = (isinstance(result, dict) and result.get("ok")
                    and not result.get("blocked"))
        # progressed only if position actually changed since last turn
        _progressed = (_p1.get("tx"), _p1.get("ty")) != session.get("prev_xy_for_log")
        session["prev_xy_for_log"] = (_p1.get("tx"), _p1.get("ty"))
        kb.record_move(str(_tgt), moved=(_movedok and _progressed), reason=reason)
    # A successful pickup/take/loot/open changes the world -> NPCs may now have
    # new dialogue, so allow revisiting them.
    if atype in ("pickup", "take", "loot", "open") and isinstance(result, dict) and result.get("ok"):
        kb.reset_talk_gate()
    # A looted/opened body/container OR a spot where we picked something up is a
    # notable location -> auto-mark it so the agent can find its way back even
    # if it never annotates on its own (e.g. returning to a crime scene).
    if atype in ("loot", "open", "pickup", "take") and isinstance(result, dict) and result.get("ok"):
        pp = state.get("player") or {}
        tgt = result.get("target") or result.get("item") or action.get("name") or "spot"
        verb = "opened" if atype == "open" else ("looted" if atype == "loot" else "found items at")
        kb.record_place(f"where I {verb} {tgt}", pp.get("tx", 0), pp.get("ty", 0),
                        kind="marked")

    p = state.get("player") or {}
    # Clean, aligned TURN LOG line for the driver console window (mirrors the
    # GUI table columns: Turn | Action | Reasoning | Result). One line, capped
    # at ~200 chars. The verbose raw line below still goes to the log file.
    try:
        _act = _action_phrase(action)
    except Exception:
        _act = str(action)
    _act = str(_act).replace("\n", " ").strip()
    _rsn = (reason or "").replace("\n", " ").strip()
    _res = result
    if isinstance(result, dict):
        _res = (result.get("did") or result.get("error")
                or result.get("ok") or "")
        for _k in ("target", "looted", "item"):
            if result.get(_k):
                _res = f"{_res}: {result.get(_k)}"
                break
    _res = str(_res).replace("\n", " ").strip()
    # Column budget so the whole line stays within ~100 chars:
    # "TURN " + 5 (turn) + " | " + 18 (action) + " | " + 45 (reason)
    # + " | " + 18 (result) = ~98.
    _A, _R, _S = 18, 45, 18

    def _fit(s, n):
        s = s if len(s) <= n else (s[: n - 1] + "\u2026")
        return f"{s:<{n}}"
    line = (f"TURN {step:>5} | {_fit(_act, _A)} | {_fit(_rsn, _R)} | "
            f"{_res[:_S]}")
    print(line[:100], flush=True)
    print(f"[{step:03d}] pos=({p.get('tx')},{p.get('ty')}) "
          f"conv={state.get('conversation_active')} "
          f"reason={reason!r} action={action} -> {result}"
          + (f"  [{session.get('last_ctx')}]" if session.get('last_ctx') else ""))
    # Overlay text for the video stream (ffmpeg drawtext reads this file live).
    # Shows what the LLM is doing + why, so viewers see the reasoning.
    if getattr(args, "overlay_file", None):
        _write_overlay(args.overlay_file, step, action,
                       session.get("own_reason") or reason,
                       thinking=session.get("last_thinking", ""), plan=kb.plan_line())
    time.sleep(args.delay)
    if state.get("held") and action.get("type") in ("attack", "combat", "wait"):
        time.sleep(1.5)      # a few blows' worth before time is held again


def _guard_category(reason: str) -> str:
    """Map a '(guard) <text>' reason to a short, STABLE category so guard-firing
    counts group sensibly (many guards share a theme). Returns '' for
    non-guard reasons (the model's own reasoning), which are not counted."""
    r = (reason or "").strip()
    if not r.startswith("(guard)"):
        return ""
    r = r[len("(guard)"):].strip().lower()
    _CATS = [
        ("thrash", ("thrashing",)),
        ("arrival", ("arrived at", "at landmark", "at target with a container")),
        ("wedged/oscillation", ("wedged", "oscillation trap", "flood-fill",
                                 "trap;", "committing to far tile")),
        ("goto-not-moving", ("goto not moving", "goto stuck", "route impassable")),
        ("stuck-in-place", ("stuck near", "stuck looping", "stuck;", "already looked here")),
        ("narrate-but-wait", ("narrated but waited",)),
        ("conversation-coerce", ("invalid ", "coerced ", "same answer looping",
                                  "ending conversation", "exhausting dialogue",
                                  "leaving", "no answers yet", "conversation hung",
                                  "advancing npc dialog", "no conversation open")),
        ("greet-new-npc", ("greeting new person",)),
        ("search-guard", ("nothing to search", "corpse not lootable",
                           "body already looted", "body empty", "emptied body")),
        ("container/loot", ("container open", "done looting", "container here")),
        ("stairs/elevation", ("stairs unclimbable", "climbing ramp",
                               "approaching", "elevated", "descend")),
        ("open-guard", ("repeated open", "no door")),
        ("move-normalize", ("move dx", "move with zero delta")),
        ("salvage", ("salvaged",)),
        ("explore", ("exploring", "no active quest lead")),
    ]
    for cat, keys in _CATS:
        if any(k in r for k in keys):
            return cat
    return "other-guard"


def _write_overlay_in_place(path: str, text: str, size: int = 2048) -> None:
    """Windows: replacing the file fails while ffmpeg has it open (stale text),
    and ffmpeg's drawtext dies if it opens the file mid-replace. Overwrite it in
    one write instead, padded with spaces so its length never changes."""
    data = text.encode("utf-8")[:size].decode("utf-8", "ignore").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_BINARY)
    try:
        os.write(fd, data.ljust(size))
    finally:
        os.close(fd)


def _write_overlay(path: str, step: int, action: dict, reason: str,
                   thinking: str = "", plan: str = "") -> None:
    """Write the stream overlay: the agent's REASONING (and raw THINKING if the
    model emits it) - NOT the action. Viewers already see the action happen in
    the game; the interesting part is *why*. Sanitized so ffmpeg drawtext
    (textfile=...:reload=1) renders it safely; pixel-wrapped to fill the frame."""
    try:
        import re as _re
        def clean(s: str) -> str:
            s = _re.sub(r"[\r\n]+", " ", str(s))
            s = _re.sub(r"[%\\]", " ", s)         # what drawtext expands in a file
            s = _re.sub(r"\s+", " ", s).strip()
            return s

        rsn = (reason or "").strip()
        if rsn.startswith("(guard)"):
            rsn = rsn[len("(guard)"):].strip()
        thk = clean(thinking or "")
        rsn = clean(rsn)

        # The overlay font (LiberationSans) is PROPORTIONAL, so wrapping by a
        # fixed character count either overflows (many caps) or wastes width
        # (mostly lowercase). Wrap by MEASURED pixel width instead, using the
        # real font metrics, so each line fills the frame. Falls back to a
        # conservative char estimate if the font can't be measured.
        # Frame is 512px wide; drawtext box at x=10, boxborder 8; leave a small
        # right margin -> usable text width ~490px.
        # go_live.ps1 draws at twice the size: 1024 wide, a strip 256 high.
        _big = os.name == "nt"
        _PX_BUDGET = 990 if _big else 490
        _STRIP = 236 if _big else 512 - 392 - 8
        _FONT_PATH = os.environ.get(
            "OVERLAY_FONT",
            os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts",
                         "arial.ttf")    # = go_live.ps1
            if os.name == "nt" else
            "/usr/share/fonts/liberation-fonts/LiberationSans-Regular.ttf")
        _FONT_SIZE = int(os.environ.get("OVERLAY_FONTSIZE", "20" if _big else "13"))    # = go_live
        _measure = None
        try:
            from PIL import ImageFont  # metrics only; no image is rendered
            _ttf = ImageFont.truetype(_FONT_PATH, _FONT_SIZE)
            _measure = lambda s: _ttf.getlength(s)
        except Exception:
            # Roughly what Arial / Liberation Sans take, as parts of the size.
            def _w(c):
                return (0.28 if c in "iljtf.,:;'!| ()-" else 0.83 if c in "mwMW"
                        else 0.69 if c.isupper() else 0.55)
            _measure = lambda s: sum(map(_w, s)) * _FONT_SIZE

        def wrap_px(s: str, budget: int, maxlines: int) -> list:
            out, cur = [], ""
            for w in s.split(" "):
                trial = (cur + " " + w).strip()
                if cur and _measure(trial) > budget:
                    out.append(cur)
                    cur = w
                    if len(out) == maxlines:    # more than fits: say so
                        while _measure(out[-1] + " ...") > budget and " " in out[-1]:
                            out[-1] = out[-1].rsplit(" ", 1)[0]
                        out[-1] = out[-1].rstrip(" ,;:-") + " ..."
                        return out
                else:
                    cur = trial
            if cur and len(out) < maxlines:
                out.append(cur)
            return out

        parts = []
        # How many lines fit the text strip (y=392..512 in go_live.sh, minus
        # the box border) at this font size; spacing matches go_live.sh.
        _spacing = max(2, _FONT_SIZE // 4)
        # (drawtext's line is a little higher than the font size)
        _max_lines = max(3, int(_STRIP // (_FONT_SIZE * 1.15 + _spacing)))
        # The plan (the quest being worked on: goal, next step, why), which
        # stays up; then the reason for this turn.
        plan = clean(plan)
        if plan:
            parts.extend(wrap_px("PLAN - " + plan, _PX_BUDGET, 2))
        if rsn:
            parts.extend(wrap_px("NOW - " + rsn if plan else rsn, _PX_BUDGET,
                                 max(2, _max_lines - len(parts))))
        # If the model emitted raw thinking (reasoning models), fill the rest
        # of the strip with it, prefixed so viewers can tell them apart.
        if thk:
            _room = max(0, _max_lines - len(parts))
            if _room:
                parts.extend(wrap_px("(thinking) " + thk, _PX_BUDGET, _room))
        text = "\n".join(parts) if parts else " "
        if os.name == "nt":
            _write_overlay_in_place(path, text)
            return
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)    # atomic so drawtext never reads a half file
    except Exception:
        pass





_FOOD_WORDS = ("beef", "mutton", "ham", "bread", "apple", "cheese", "fish", "meat",
               "sausage", "egg", "cake", "grapes", "carrot", "fruit", "potion", "pumpkin",
               "ribs", "chicken", "flounder", "trout", "jerky", "roll", "pastry")


def _sail(exult, action: dict, state: dict, session: dict, step: int, window=None) -> dict:
    """Steer the ship we are on to the water nearest a place: plan round the
    coasts, go leg by leg, plan anew when something is in the way. Stops for what
    would stop a player."""
    st = exult.observe()
    ship = st.get("ship")
    if not ship:
        return {"ok": False, "error": "you are not under sail: go aboard a ship that is "
                                      "yours, then 'use' its sails"}
    try:
        goal = (int(action["tx"]), int(action["ty"]))
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "say where to sail: \"tx\" and \"ty\""}

    def far(a, b):
        return max(abs(a[0] - b[0]), abs(a[1] - b[1]))
    at = start = (ship["tx"], ship["ty"])
    berth, asked = None, goal
    if action.get("land"):
        berth = exult.act({"type": "berth", "tx": goal[0], "ty": goal[1]})
        if not berth.get("ok"):
            return berth
        print(f"[{step:03d}] berth near {goal}: {berth}")
        goal = tuple(berth["from"])
        if far(at, berth["at"]) <= 3:
            return {"ok": False, "error": "you lie alongside already: 'use' the gangplank and go "
                                          f"ashore at ({berth['ashore'][0]},{berth['ashore'][1]})"}
    before = _trouble(state)
    known = {n.get("id") for n in state.get("nearby") or [] if n.get("hostile")}
    avoid, stop, off = [], "", None
    end = time.time() + 420
    while not stop:
        r = exult.act({"type": "sea_route", "tx": goal[0], "ty": goal[1],
                       "avoid": ";".join(f"{x},{y}" for x, y in avoid)})
        way = r.get("route") or [] if isinstance(r, dict) else []
        off = r.get("off") if isinstance(r, dict) else None
        if isinstance(r, dict) and not r.get("ok"):
            return r
        if not way:
            print(f"[{step:03d}] no sea route: {r}")
            break
        print(f"[{step:03d}] sailing to {goal}: {len(way)} legs, ends {off} tiles off")
        blocked = False
        for pt in way:
            exult.act({"type": "sail_leg", "tx": pt[0], "ty": pt[1]})
            while True:
                time.sleep(0.2)
                st = exult.observe()
                ship = st.get("ship") or {}
                at = (ship.get("tx", at[0]), ship.get("ty", at[1]))
                bad = next((t for k, t in _trouble(st).items() if k not in before), None)
                foe = next((str(n.get("name")) + " is "
                            + (f"attacking {n['attacking']}" if n.get("attacking") else "near")
                            for n in st.get("nearby") or []
                            if n.get("hostile") and n.get("id") not in known
                            and max(abs(n.get("dx", 99)), abs(n.get("dy", 99))) <= 14), None)
                stop = ("you are no longer under sail" if not ship
                        else "someone spoke to you" if st.get("conversation_in_progress")
                        else (st.get("held_why") or "you are attacked") if st.get("held")
                        else bad or (f"a hostile {foe}" if foe else "")
                        or ("it is a long way" if time.time() > end else ""))
                if stop or far(at, pt) <= 6:
                    break
                if not ship.get("moving"):
                    blocked = True
                    break
            if stop or blocked:
                break
        if stop or not blocked:
            break
        # Something the sea chart doesn't show: a rock, a jetty, another ship.
        d = max(1, far(at, pt))
        for n in (12, 18):
            avoid.append((at[0] + (pt[0] - at[0]) * min(n, d) // d,
                          at[1] + (pt[1] - at[1]) * min(n, d) // d))
        if len(avoid) > 24:
            stop = "there is always something in the way"
    if stop:
        exult.act({"type": "stop"})
    else:                       # let the last leg run out
        for _ in range(10):
            time.sleep(0.2)
            st = exult.observe()
            if not (st.get("ship") or {}).get("moving"):
                break
        if berth and far(at, goal) <= 14:
            # First right onto the line (a turn may throw her off it), then
            # straight in along her keel.
            for spot in (goal, goal, berth["at"]):
                exult.act({"type": "sail_leg", "tx": spot[0], "ty": spot[1]})
                for _ in range(100):
                    time.sleep(0.2)
                    ship = exult.observe().get("ship") or {}
                    if not ship.get("moving"):
                        break
                print(f"[{step:03d}] coming in: wanted {tuple(spot)}, at "
                      f"({ship.get('tx')},{ship.get('ty')})")
    ship = exult.observe().get("ship") or {}
    at = (ship.get("tx", at[0]), ship.get("ty", at[1]))
    if berth and not stop:
        if far(at, berth["at"]) <= 2:
            session["last_bump"] = (
                f"Your ship lies alongside at ({at[0]},{at[1]}). 'use' the sails to furl them, 'use' the "
                f"gang plank on the land side, then go ashore at ({berth['ashore'][0]},{berth['ashore'][1]}).")
            return {"ok": True, "did": "sail", "tx": at[0], "ty": at[1]}
        goal = asked
        print(f"[{step:03d}] missed the berth: at {at}, wanted {berth}")
    if at == start and not stop:
        return {"ok": False, "error": "no way there by water from here" if off is None or off > 30
                else "the ship is as near as it gets by water already"}
    session["last_bump"] = (
        f"You sailed from ({start[0]},{start[1]}) to ({at[0]},{at[1]}), {far(at, goal)} tiles from "
        f"({goal[0]},{goal[1]})" + (f", and stopped: {stop}." if stop else
                                    " - as near as the open water goes." if far(at, goal) > 12 else "."))
    return {"ok": True, "did": "sail", "tx": at[0], "ty": at[1]}


def _walk_the_trail(exult, kb, state: dict, goal: tuple, result: dict,
                    session: dict, step: int) -> dict:
    """Walk to a tile too far off to plan in one go: by the points of ways
    walked before, or where there are none, towards it stretch by stretch. Stops
    when somebody speaks to us, someone hostile comes near or we get hurt, as a
    player would. Returns the result to report for the goto."""
    pp = state.get("player") or {}
    here = (pp.get("tx"), pp.get("ty"))
    if here[0] is None:
        return result

    def far(a, b):
        return max(abs(a[0] - b[0]), abs(a[1] - b[1]))
    w = {"at": here, "from": here, "stop": ""}
    # Enemies already here when we set out don't stop us: we may be fleeing.
    _known = {n.get("id") for n in state.get("nearby") or [] if n.get("hostile")}
    hp = pp.get("hp") or 0
    _before = _trouble(state)
    _end = time.time() + 420

    def plan(pt) -> bool:
        r = exult.act({"type": "goto", "tx": pt[0], "ty": pt[1],
                       "wade": session.get("wade") or 0, "tread": session.get("tread") or 0})
        w["swamp"] = isinstance(r, dict) and bool(r.get("swamp"))
        w["harm"] = r.get("error") if isinstance(r, dict) and r.get("harm") else None
        return isinstance(r, dict) and bool(r.get("ok"))

    def walk(pt) -> bool:
        """Follow the walk under way to pt; True when we came close to it."""
        last, still = None, 0
        while True:
            time.sleep(0.25)
            st = exult.observe()
            q = st.get("player") or {}
            w["at"] = at = (q.get("tx"), q.get("ty"))
            still = still + 1 if at == last and not st.get("moving") else 0
            last = at
            bad = _trouble(st)
            hurt = next((t for k, t in bad.items() if k not in _before), None)
            if hurt and _wait_for_stragglers(exult, bad, _before) and plan(pt):
                hurt, last, still = None, None, 0
            foe = next((str(n.get("name")) + " is "
                        + (f"attacking {n['attacking']}" if n.get("attacking") else "near")
                        for n in st.get("nearby") or [] if n.get("hostile")
                        and n.get("id") not in _known
                        and n.get("condition") not in ("sleeping", "paralyzed")
                        and max(abs(n.get("dx", 99)), abs(n.get("dy", 99))) <= 14), None)
            if st.get("conversation_in_progress"):
                w["stop"] = "someone spoke to you"
            elif st.get("held"):
                w["stop"] = st.get("held_why") or "you are attacked"
            elif foe:
                w["stop"] = f"a hostile {foe}"
            elif hurt:
                w["stop"] = hurt
            elif (q.get("hp") or 0) < hp - 1:
                w["stop"] = "you were hurt"
            elif time.time() > _end:
                w["stop"] = "it is a long way"
            if w["stop"] or still >= 4 or far(at, pt) <= 2:
                break
        if far(w["at"], pt) <= 6:
            kb.record_trail(w["from"], w["at"])
            w["from"] = w["at"]
            return True
        return False

    route = kb.find_route(here, goal)
    if route:
        print(f"[{step:03d}] following the trail to {goal}: {len(route)} points")
        k, misses, blocked = 0, 0, set()
        while k < len(route) and not w["stop"]:
            # Head for the furthest point that can be planned from here.
            ahead = [k]
            while ahead[-1] + 1 < len(route) and far(route[ahead[-1] + 1], w["at"]) <= 60:
                ahead.append(ahead[-1] + 1)
            hop = next((i for i in reversed(ahead[-4:]) if plan(route[i])), None)
            if hop is None:
                # A gap in the trail can have a mountain in it: go another way.
                blocked.add((tuple(w["at"]), tuple(route[k])))
                if k:
                    blocked.add((tuple(route[k - 1]), tuple(route[k])))
                route = kb.find_route(w["at"], goal, avoid=blocked) if len(blocked) < 12 else []
                k = 0
                if not route:
                    w["stop"] = "found no way on from there"
            elif walk(route[hop]):
                k, misses = hop + 1, 0
            else:
                misses += 1
                if misses >= 3 and not w["stop"]:
                    w["stop"] = "could not get any further"
    else:
        # New country: the stretch that gets us furthest on, nearest to the
        # straight line first, bending round what is in the way.
        print(f"[{step:03d}] no known way to {goal}: heading towards it")
        nearest, tried = far(here, goal), set()
        while not w["stop"] and far(w["at"], goal) > 45:
            x, y = w["at"]
            ang = math.atan2(goal[1] - y, goal[0] - x)
            pts = [(int(x + d * math.cos(ang + math.radians(a))),
                    int(y + d * math.sin(ang + math.radians(a))))
                   for a in (0, 25, -25, 50, -50, 75, -75) for d in (48, 32, 18)]
            pts = [q for q in pts if (q[0] // 6, q[1] // 6) not in tried]
            pt = next((q for q in pts if plan(q)), None)
            if pt is None:
                w["stop"] = "found no way on from there"
                break
            tried.add((pt[0] // 6, pt[1] // 6))
            walk(pt)
            if far(w["at"], goal) < nearest - 4:
                nearest, tried = far(w["at"], goal), set()
            elif len(tried) >= 8 and not w["stop"]:
                w["stop"] = "could not get any further"
    at = w["at"]
    if w.get("swamp") and w["stop"].startswith("found no way"):
        w["stop"] += " but through a SWAMP, which poisons all of you (\"wade\":true does it)"
    elif w.get("harm") and w["stop"].startswith("found no way"):
        w["stop"] = w["harm"]
    session["trail_at"] = at
    if not w["stop"]:
        r = exult.act({"type": "goto", "tx": goal[0], "ty": goal[1]})
        if isinstance(r, dict) and r.get("ok"):
            return r
        w["stop"] = "found no way for the last stretch"
    exult.act({"type": "stop"})
    if at == here:
        return result
    session["last_bump"] = (f"You walked towards ({goal[0]},{goal[1]}) and stopped at "
                            f"({at[0]},{at[1]}), {far(at, goal)} tiles short: {w['stop']}.")
    return {"ok": True, "did": "goto", "tx": at[0], "ty": at[1]}


_SIGHT_LOOK = {          # how a thing looks, where its name alone does not say
    "moongate": "a glowing doorway of light",
    "standing stone": "tall upright stones",
    "monolith": "one great upright stone",
    "cavern": "a cave mouth",
    "ship": "a sailing ship",
    "campfire": "a fire on the ground",
    "knight's bridge piece": "giant game pieces standing on a great chequered board laid in the ground",
}
_SIGHT_PLACES = ("moongate", "standing stone", "monolith", "meteor", "generator", "black gate",
                 "altar", "pedestal", "shrine", "sword in a stone", "cavern", "cave door", "knight's bridge")


def _what_lies(names: str) -> str:
    """"corpse" on an altar is human remains: say so."""
    return ", ".join("human remains" if n.strip().lower() in ("corpse", "body", "skeleton body", "bones") else n.strip()
                     for n in names.split(","))


def _near_known_gate(kb, x: int, y: int) -> bool:
    return any("moongate" in str(r.get("name", "")).lower()
               and max(abs(r.get("tx", 0) - x), abs(r.get("ty", 0) - y)) <= 16 for r in kb.places.values())


def _sights(state: dict, kb) -> list:
    """The striking things on the screen, like things near each other as one:
    [(name, how many, x, y, how it looks)], nearest first. A gate in a ring of
    stones is told as that."""
    pp = state.get("player") or {}
    px, py = pp.get("tx"), pp.get("ty")
    if px is None:
        return []
    groups: list = []
    laid: dict = {}             # an altar's place -> what lies on it
    reach = None
    for o in sorted(state.get("sights") or [], key=lambda o: max(abs(o["dx"]), abs(o["dy"]))):
        name, x, y = str(o["name"]).strip(), px + o["dx"], py + o["dy"]
        if name.lower() == "cavern":
            # The rock of a cave lies inside the mountain, where nobody sees it;
            # only what we could walk right up to shows from outside.
            if reach is None:
                reach = _reachable_offsets(state) or set()
            if not any((o["dx"] + i, o["dy"] + j) in reach for i in range(-2, 3) for j in range(-2, 3)):
                continue
        if name.lower() == "moongate":
            name = "blue moongate" if o.get("shape") == 777 else "red moongate"
        try:
            b = kb.building_at(x, y)
            if b is not None and b is not kb.building_at(px, py):
                continue            # under a roof we are not under
        except Exception:
            pass
        if o.get("on") or o.get("blood"):
            laid[(x, y)] = ", ".join(filter(None, [
                "with " + _what_lies(o["on"]) + " lying on it" if o.get("on") else "",
                "blood all around" if o.get("blood") else ""]))
        span = {"standing stone": 24, "cavern": 44, "knight's bridge piece": 44}.get(name.lower(), 10)
        g = next((g for g in groups if g[0].lower() == name.lower()
                  and max(abs(g[1][0][0] - x), abs(g[1][0][1] - y)) <= span), None)
        g[1].append((x, y)) if g else groups.append((name, [(x, y)]))
    stones = [g for g in groups if g[0].lower() == "standing stone"]
    out = []
    for name, at in groups:
        low = name.lower()
        look = _SIGHT_LOOK.get("moongate" if "moongate" in low else low, "")
        look = "; ".join(filter(None, [look] + sorted({laid[p] for p in at if p in laid})))
        if low == "standing stone":
            if _near_known_gate(kb, *at[0]) or any("moongate" in g[0].lower() and max(abs(g[1][0][0] - at[0][0]), abs(g[1][0][1] - at[0][1])) <= 16
                   for g in groups):
                continue            # told with the gate they stand round
            look += ", set in a ring" if len(at) >= 3 else ""
        x, y = at[0]
        if "moongate" in low:
            ring = next((g for g in stones if max(abs(g[1][0][0] - x), abs(g[1][0][1] - y)) <= 16), None)
            look += ", inside a ring of tall standing stones" if ring else ""
        out.append((name, len(at), x, y, look))
    return out


def _sight_line(s: tuple, px: int, py: int) -> str:
    name, n, x, y, look = s
    return (f"{name}{f' x{n}' if n > 1 else ''} at ({x},{y}), {_compass(x - px, y - py)}"
            + (f": {look}" if look else ""))


def _remember_sights(sights: list, kb) -> None:
    """Striking landmarks go on the agent's map by themselves, once each."""
    for k in [k for k, r in kb.places.items() if str(r.get("note")) == "the rock of a cave: a way in may be near"
              or str(r.get("name", "")).startswith("standing stone (")
              and _near_known_gate(kb, r.get("tx", 0), r.get("ty", 0))]:
        del kb.places[k]        # the ring was seen first, then the gate in it
    for name, n, x, y, look in sights:
        low = name.lower()
        if not any(w in low for w in _SIGHT_PLACES) or (low == "standing stone" and n < 3):
            continue
        if any(low.split()[-1] in str(r.get("name", "")).lower() and max(abs(r.get("tx", 0) - x), abs(r.get("ty", 0) - y)) <= 24
               for r in kb.places.values()):
            continue
        kb.record_place(f"{name} ({x},{y})", x, y, kind="place", note=look)


_FURNISHINGS = ("chair", "table", "door", "bed", "stairs", "light source", "fence", "sign",
                "post", "window", "desk", "stove", "crops", "winch", "portcullis", "gateway")


def _note_passed(st: dict, kb, seen: dict) -> None:
    """Gather what is in view at this moment of a walk and worth telling: people
    and creatures, landmarks, bodies, chests, loose things. Not what stands in
    a building we are not in."""
    pp = st.get("player") or {}
    px, py = pp.get("tx"), pp.get("ty")
    if px is None:
        return
    sights = _sights(st, kb)
    _remember_sights(sights, kb)
    for s in sights:
        key = ("sight", s[0].lower(), s[2] // 16, s[3] // 16)
        if key not in seen or len(s[4]) > len(seen[key][4]):      # the fullest view
            seen[key] = (s[0] + (f" x{s[1]}" if s[1] > 1 else ""), s[2], s[3], False, s[4])
    reach = _reachable_offsets(st)
    rows = (st.get("grid") or "").split("\n")
    for k, lst in (("who", st.get("nearby")), ("what", st.get("objects"))):
        for o in lst or []:
            # Inside a mountain nobody sees it: a key in a cave under the hill.
            dx, dy = o.get("dx", 0), o.get("dy", 0)
            if reach and rows[0]:
                r, c = len(rows) // 2 + dy, len(rows[0]) // 2 + dx
                cell = rows[r][c] if 0 <= r < len(rows) and 0 <= c < len(rows[r]) else ""
                if k == "who" and cell and cell in "^#" or k == "what" and not any(
                        (dx + i, dy + j) in reach for i in range(-2, 3) for j in range(-2, 3)):
                    continue
            name = str(o.get("name") or "")
            low = name.lower()
            if not name or o.get("in_party"):
                continue
            mark = any(w in low for w in ("lever", "switch"))
            if k == "what" and not mark and (
                    any(w in low for w in _FURNISHINGS) or "moongate" in low
                    or any(low in s[0].lower() for s in sights)
                    or (o.get("owned") and not o.get("body")) or o.get("corpse")):
                continue
            x, y = px + o.get("dx", 0), py + o.get("dy", 0)
            # A person who walks along with us is told once, a thing per tile.
            key = (k, name) if k == "who" and name[:1].isupper() else (k, name, x // 4, y // 4)
            if key in seen or (k == "who" and sum(1 for s in seen if s[:2] == (k, name)) >= 6):
                continue
            try:
                b = kb.building_at(x, y)
                if b is not None and b is not kb.building_at(px, py):
                    continue
            except Exception:
                pass
            seen[key] = (name, x, y, bool(o.get("hostile")), "")


def _scan_houses(exult, kb) -> None:
    try:
        r = exult.request({"cmd": "buildings", "radius": 40})
        if isinstance(r, dict) and r.get("ok"):
            kb.update_buildings(r.get("buildings") or [], kb.turn_counter)
    except Exception as e:
        print(f"[walk] no look at the houses on the way: {e!r}", flush=True)


def _tell_passed(seen: dict, st: dict, kb, seen_way=None) -> None:
    """Put what a walk went past, and what is no longer in view, before the
    agent on its next turn; landmarks go on its map."""
    pp = st.get("player") or {}
    px, py = pp.get("tx", 0), pp.get("ty", 0)
    now = {(o.get("name"), px + o.get("dx", 0), py + o.get("dy", 0))
           for o in (st.get("objects") or []) + (st.get("nearby") or [])}
    names_now = {n[0] for n in now}
    spots: dict = {}
    in_view = {(s[0].lower(), s[2] // 16, s[3] // 16) for s in _sights(st, kb)}
    told = []
    for key, (name, x, y, hostile, look) in seen.items():
        if key[0] == "sight":
            if key[1:] not in in_view:
                told.append(f"{name} ({x},{y})" + (f": {look}" if look else ""))
            continue
        if (name, x, y) in now or (key[0] == "who" and name in names_now):
            continue
        spots.setdefault(name + (" (HOSTILE)" if hostile else ""), []).append((x, y))
    told += [f"{n}{f' x{len(at)}' if len(at) > 1 else ''} " + " ".join(f"({x},{y})" for x, y in at[:3])
             for n, at in spots.items()]
    # A house seen for the first time, all along the way (a roof among trees).
    way = seen_way or [(px, py)]
    for r in list(kb.buildings.values()):
        if (r.get("told") or r.get("visited") or r.get("looks_like") in ("building", "town gate")
                or kb.is_not_a_building(r)):
            continue
        if min(max(abs(min(max(x, r["x0"]), r["x1"]) - x), abs(min(max(y, r["y0"]), r["y1"]) - y))
               for x, y in way) <= 20:
            r["told"] = True
            told.insert(0, f"a house new to you, {r['id']}: {r.get('looks_like')} at "
                           f"({r['x0']}-{r['x1']},{r['y0']}-{r['y1']})"
                           + (f", door ({r['doors'][0][0]},{r['doors'][0][1]})" if r.get("doors") else ""))
    kb.passed_by = (kb.turn_counter, told[:18])


def _wait_for_arrival(exult, window, kb, args, step, session=None) -> None:
    """After a goto starts a walk, poll the game (NO LLM call) until the avatar
    ARRIVES, stops, or times out - so a whole multi-tile journey costs ONE LLM
    turn instead of one per tile. Only engine ticks are consumed; the video
    keeps flowing. Bounded so a stuck/looping walk can't hang the loop; the
    normal per-turn guards then handle a genuine block on the next real turn."""
    import time as _t
    _MAX_POLLS = 120           # hard cap (~30 s: a long cross-town walk)
    _POLL_DELAY = 0.25         # seconds between polls (engine keeps moving)
    _STILL_LIMIT = 8           # same-tile polls = arrived/stopped (opening a
                               # door on the way pauses the walk for a second)
    _still_walking = False
    _last_xy = None
    _still = 0
    st = {}
    _reissues, _reissue_xy = 0, None
    _before, _bad = None, None
    _tp0 = (session or {}).get("teleports_upto")
    _seen: dict = {}
    _way: list = []            # the tiles the walk was seen on
    for _i in range(_MAX_POLLS):
        _t.sleep(_POLL_DELAY)
        try:
            st = exult.observe()
        except Exception:
            break
        p = st.get("player") or {}
        xy = (p.get("tx"), p.get("ty"))
        moving = bool(st.get("moving"))
        if xy[0] is not None:
            _way.append(xy)
            if kb is not None and len(_way) % 16 == 0:      # houses along the way
                _scan_houses(exult, kb)
        if kb is not None:
            try:
                _note_passed(st, kb, _seen)
            except Exception as _e:
                print(f"[walk] could not note what we passed: {_e!r}", flush=True)
        # Keep the inspector/overlay lively during the walk.
        if window is not None and getattr(window, "available", False):
            try:
                window.set_gstatus(f"walking to destination... at {xy}")
            except Exception:
                pass
        _still_walking = moving and _i == _MAX_POLLS - 1
        if st.get("held"):
            break                       # attacked on the way: time has stopped
        _tpn = (st.get("teleported") or {}).get("seq", 0)
        if _tp0 is not None and _tpn != _tp0:
            exult.act({"type": "stop"})     # not where we thought: look first
            break
        _tp0 = _tpn
        _now_bad = _trouble(st)
        if _before is None:
            _before = session.get("trouble_told", _now_bad) if session is not None else _now_bad
        _bad = next((t for k, t in _now_bad.items() if k not in _before), None)
        if _bad:
            exult.act({"type": "stop"})
            _tg = (session or {}).get("goto_target")
            if _tg and _wait_for_stragglers(exult, _now_bad, _before):
                _r = exult.act({"type": "goto", "tx": _tg[0], "ty": _tg[1],
                                "wade": (session or {}).get("wade") or 0, "tread": (session or {}).get("tread") or 0})
                if isinstance(_r, dict) and _r.get("ok"):
                    _bad, _still, _last_xy = None, 0, None
                    continue
            break
        if not moving:
            # The engine drops the walk when it stops to open a door on the
            # way (seen live: every goto through a doorway ended two tiles
            # past it, reported as "no path"). If we're short of the target
            # and have moved since the last try, carry on walking.
            _tg = (session or {}).get("goto_target")
            if (_tg and _reissues < 4 and xy[0] is not None and xy != _reissue_xy
                    and max(abs(_tg[0] - xy[0]), abs(_tg[1] - xy[1])) > 3):
                _reissue_xy = xy
                _reissues += 1
                try:
                    _r = exult.act({"type": "goto", "tx": _tg[0], "ty": _tg[1],
                                    "wade": (session or {}).get("wade") or 0, "tread": (session or {}).get("tread") or 0})
                except Exception:
                    break
                if isinstance(_r, dict) and _r.get("ok") and not _r.get("arrived"):
                    continue
            break                       # engine says the walk finished
        if xy == _last_xy:
            _still += 1
            if _still >= _STILL_LIMIT:
                break                   # position hasn't changed = arrived/blocked
        else:
            _still = 0
            _last_xy = xy
    if kb is not None:
        _scan_houses(exult, kb)
        _tell_passed(_seen, st, kb, _way)
    # Mark walked tiles as visited so fog-of-war exploration stays accurate.
    try:
        p = (exult.observe().get("player") or {})
        if p.get("tx") is not None and kb is not None:
            kb.record_visit(p.get("tx", 0), p.get("ty", 0))
    except Exception:
        p = {}
    # Tell the model if the walk ended short of the target. The engine's goto
    # says ok when it STARTS a walk, so without this a target with no open path
    # (inside a closed building, behind a wall) looks like a success.
    _tgt = session.pop("goto_target", None) if session is not None else None
    if _bad and session is not None:
        session["last_bump"] = f"You broke off your walk: {_bad}."
        return
    if _tgt and p.get("tx") is not None:
        _gx, _gy, _gname, _z0 = _tgt
        _d = max(abs(_gx - p["tx"]), abs(_gy - p["ty"]))
        _prec = kb.place_rec(_gname) if (kb is not None and _gname) else None
        _what = f"the {_gname}" if _gname else f"({_gx},{_gy})"
        _z1 = p.get("tz", 0) or 0
        if _z1 >= _STOREY and _z1 - _z0 >= 3 and _d <= 2:
            # goto found the ground at the target blocked and settled for the
            # nearest place to stand - on TOP of the structure (a closed
            # gatehouse's wall-walk). Seen live: 30+ turns of gateway <-> stairs.
            # Or it took the stairs to a real upper floor, which is fine: say
            # where we are, not why. (A rug is a step up too, hence the 3.)
            session["last_bump"] = (
                f"Your goto to {_what} took you UP (height {_z0} -> {_z1}): you "
                "are on an upper floor or the top of a structure there, not on "
                "the ground below." + _tip(" Walking there again won't get you through at "
                "ground level - something has to open first, or find another "
                "way."))
            _offer_screenshot(session, args, step, "you ended up above ground level")
        if not _prec and _gname and _d <= 2:
            # Ended beside a visible thing (arrived, or a tile or two short):
            # give the close look the walk was for.
            try:
                _ex = _examine_view(exult.observe(), _gname, exult)
                if _ex.get("found"):
                    _hand_examine(session, kb, _ex, step)
            except Exception:
                pass
        if not _prec and 1 < _d <= 2:
            # Blocked from the last step or two (it's inside a stall, on a
            # table...). That's as close as it gets - say so, rather than
            # sending the model off to find a way in.
            session["last_bump"] = (
                f"You are {_d} tiles from {_what} - as close as you can get to "
                "it. A close look at it is under \"examined\".")
        elif isinstance(st, dict) and (st.get("teleported") or {}).get("seq", 0) != _tp0:
            pass    # moved at a stroke: told as "teleported"
        elif _still_walking:
            session["last_bump"] = (
                f"You are still walking toward {_what} ({_d} tiles to go) - it "
                "is a long way." + _tip(" Repeat the goto to carry on."))
        elif (_gname and _d <= 6 and any(
                (n.get("name") or "").lower() == _gname.lower()
                for n in ((st.get("nearby") or []) if isinstance(st, dict) else []))):
            pass    # within talking distance of the person we walked to
        elif _d > (_ARRIVAL_RADIUS if _prec else 2):
            session["last_bump"] = (
                f"Your goto did NOT reach {_what}: you stopped at "
                f"({p['tx']},{p['ty']}), {_d} tiles from ({_gx},{_gy})."
                + _tip(" There may be no open path to it - e.g. it is inside a closed building or "
                "behind a wall. Look for a door into that area (local_map can "
                "help), rather than repeating the same goto."))



def run_loop(args, window: "ThoughtsWindow", ollama, exult_proc=None) -> None:
    recent_positions: list = []
    session = {"picked": set(), "searched_body": False}
    kb = KnowledgeBase.load(args.memory_file) if args.memory_file else KnowledgeBase()
    # Tool-call stats are per-RUN health metrics: reset them so a run's error
    # rates (e.g. 'open') reflect THIS run, not all history. Durable memory
    # (quests, notes, places, plot summary) is preserved by load().
    kb.reset_tool_stats()
    if args.memory_file:
        print(f"[+] Loaded journal: {len(kb.quests)} quests, "
              f"{len(kb.npcs)} NPCs, {len(kb.topics)} topics")
        # Seed the agent's context on load with a brief orientation of where it
        # left off (open quests, known places, what it's learned), so it resumes
        # with continuity instead of re-discovering everything. Shown as the
        # first alert; cleared after a few turns.
        _orient = kb.orientation_summary() if _ADVICE else ""
        if _orient:
            session["hint"] = _orient
            session["hint_ttl"] = 3
            print("[+] Seeded orientation summary into context")
    exult = ExultClient(args.host, args.port)
    saved_this_run = False
    try:
        exult.connect()
        print(f"[+] Connected to Exult bridge: {exult.ping()}")
        exult.act({"type": "hold_on_attack"})    # time waits for us in a fight
        # Start looping background music for the stream. The driver holds the
        # single-client bridge, so an external play.py can't get in once we're
        # connected - starting it here is the reliable path. A fresh --newgame
        # never auto-starts the map theme.
        if getattr(args, "music", True):
            try:
                r = exult.act({"type": "play_music",
                               "track": args.music_track, "repeat": 1})
                print(f"[+] Music: {r}")
            except Exception as e:
                print(f"[!] Music start failed: {e}")
        _last_game_save = time.time()    # wall-clock gate for periodic saves
        for step in range(args.steps):
            try:
                _do_turn(args, window, ollama, exult, step, recent_positions, kb, session)
                # HIGH-LEVEL NAVIGATION: if the turn issued a goto (walk started),
                # let the avatar WALK TO COMPLETION here - poll the game WITHOUT
                # calling the LLM again until it arrives, stops, or times out. This
                # turns navigation into ONE strategic decision instead of a
                # per-tile joystick loop (was ~87% of turns), freeing the model's
                # turns/context for strategy. Video keeps flowing (engine ticks);
                # only LLM turns are saved.
                if session.get("last_action_type") in ("goto", "move"):
                    _wait_for_arrival(exult, window, kb, args, step, session)
                if args.memory_file:     # every turn: a crash loses nothing
                    kb.save(args.memory_file)
                # Periodically save the GAME so progress survives a crash/close.
                # Wall-clock gated (default 30 min) - NOT per-turn - because an
                # in-game save is a synchronous full-savegame disk write on the
                # engine's main thread and hitches video/gameplay; doing it often
                # is both costly and pointless.
                if time.time() - _last_game_save >= args.save_interval:
                    try:
                        r = exult.act({"type": "save"})
                        saved_this_run = True
                        _last_game_save = time.time()
                        print(f"[{step:03d}] game saved (periodic) -> {r}")
                    except Exception as e:
                        print(f"[{step:03d}] game save failed: {e}")
            except (ConnectionError, OSError) as e:
                print(f"[{step:03d}] connection issue: {e}; reconnecting...")
                try:
                    exult.close()
                    exult.connect()
                except Exception as e2:
                    print(f"[{step:03d}] reconnect failed: {e2}")
                    time.sleep(args.delay)
            except Exception as e:  # any other per-turn error: log and continue
                print(f"[{step:03d}] turn error: {type(e).__name__}: {e}")
                traceback.print_exc()
                time.sleep(args.delay)
    finally:
        if args.memory_file:
            kb.save(args.memory_file)
        # Save the GAME before disconnecting. This is essential when we (the
        # driver) launched Exult and will terminate it on exit, so in-game
        # progress is not lost.
        try:
            r = exult.act({"type": "save"})
            print(f"[+] Final game save -> {r}")
        except Exception as e:
            print(f"[!] Final game save failed: {e}")
        exult.close()
        if window.available:
            window.close()


def _load_agent_env() -> None:
    """Load operator/deployment config from a gitignored 'agent.env' (KEY=VALUE)
    next to this module, into os.environ (without overriding already-set vars).
    Keeps deployment-specific values (LLM host, model, bridge host/port) OUT of
    the tracked source. Real env vars take precedence."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent.env")
    if not os.path.isfile(path):
        return
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


def main() -> int:
    _load_agent_env()
    ap = argparse.ArgumentParser(description="Drive Exult with an Ollama LLM.")
    # Defaults come from agent.env / environment (deployment-specific), with
    # only GENERIC loopback fallbacks in code - no server names, model, or
    # secrets are baked into the tracked source.
    ap.add_argument("--host", default=os.environ.get("AGENT_BRIDGE_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("AGENT_BRIDGE_PORT", "45999")))
    ap.add_argument("--model", default=os.environ.get("AGENT_MODEL", ""))
    ap.add_argument("--ollama-host",
                    default=os.environ.get("AGENT_OLLAMA_HOST", "http://127.0.0.1:11434"))
    ap.add_argument("--llm-timeout", type=float, default=120.0,
                    help="seconds to wait for one model reply (raise it for "
                         "manual_model.py, where a person answers)")
    ap.add_argument("--steps", type=int, default=50)
    ap.add_argument("--delay", type=float, default=1.5, help="seconds between turns")
    ap.add_argument("--dry-run", action="store_true", help="skip Ollama; scripted moves")
    ap.add_argument("--advice", choices=("on", "off"), default=None,
                    help="let the driver add its own warnings and tips to the state "
                         "the model reads (default: on, but off with --no-guards)")
    ap.add_argument("--no-guards", action="store_true",
                    help="never replace the model's action. Only steps that carry "
                         "out its own choice remain: names/offsets -> tiles, an "
                         "answer given by its text, turning pages of speech")
    ap.add_argument("--show-thoughts", action="store_true", help="open the local LLM thinking window (tkinter)")
    ap.add_argument("--inspector", action="store_true",
                    help="serve the inspector over HTTP so a browser on another "
                         "machine (e.g. a Windows box) can watch all agent data")
    ap.add_argument("--inspector-port", type=int, default=8092,
                    help="port for the remote inspector (default 8092)")
    ap.add_argument("--throttle-ms", type=int, default=0,
                    help="pause before each LLM call to let the GPU cool (0-5000 ms; "
                         "the inspector's throttle control starts at this value)")
    ap.add_argument("--inspector-host", default="0.0.0.0",
                    help="bind address for the remote inspector (default all interfaces)")
    ap.add_argument("--screenshot", action="store_true",
                    help="write a PNG each turn (for stream.py --from-file)")
    ap.add_argument("--music", action="store_true", default=True,
                    help="start looping background music on connect (default on)")
    ap.add_argument("--no-music", dest="music", action="store_false",
                    help="do not auto-start music")
    ap.add_argument("--music-track", type=int, default=9,
                    help="music track number to loop (default 9)")
    ap.add_argument("--overlay-file",
                    default=(os.path.join(os.environ.get("TEMP", "."),
                                          "exult_overlay.txt")
                             if os.name == "nt" else "/tmp/exult_overlay.txt"),
                    help="write current action+reasoning here each turn for the "
                         "stream's on-screen text overlay (ffmpeg drawtext reads it)")
    ap.add_argument("--raw-log", action="store_true",
                    help="append the exact prompt+reply for EVERY turn to raw_comms.log "
                         "(parse failures are always logged regardless)")
    ap.add_argument("--exult-exe", default=None,
                    help="path to Exult.exe (auto-detected at repo root if omitted)")
    ap.add_argument("--no-launch", action="store_true",
                    help="do not auto-launch Exult; require it to be running")
    ap.add_argument("--memory-file", default="agent_memory.json",
                    help="persist the agent's journal/known-NPCs here across "
                         "driver restarts (set to '' to disable)")
    ap.add_argument("--save-interval", type=float, default=1800.0,
                    help="minimum seconds between in-game saves (default 1800 "
                         "= 30 min); an in-game save is a synchronous disk write "
                         "that hitches the stream, so keep it infrequent")
    ap.add_argument("--save-every", type=int, default=40,
                    help="save the in-game progress every N turns")
    ap.add_argument("--num-ctx", type=int, default=8192,
                    help="Ollama context window (tokens). Must exceed the prompt "
                         "size or the prompt is silently truncated (Ollama default "
                         "is only 2048).")
    ap.add_argument("--think", action="store_true",
                    help="Keep the reasoning model's thinking channel ON (for "
                         "troubleshooting - captured to raw_comms.log). Off by "
                         "default for stability/speed.")
    ap.add_argument("--log-file", default=None,
                    help="also mirror all console output to this file (a "
                         "built-in tee) so the turn log is visible LIVE in the "
                         "console AND saved. Robust and headless-friendly.")
    args = ap.parse_args()
    global _ADVICE
    _ADVICE = (args.advice or ("off" if args.no_guards else "on")) == "on"
    KnowledgeBase.ADVICE = _ADVICE
    print(f"[+] Driver guards {'off' if args.no_guards else 'on'}, advice {'on' if _ADVICE else 'off'}")

    # A plain `kill` (SIGTERM) must still run the normal shutdown - the final
    # game + memory save in run_loop's finally. Python's default SIGTERM
    # action exits without it, which is how restarts lost the game state.
    def _on_sigterm(signum, frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, _on_sigterm)

    # Built-in tee: mirror stdout/stderr to --log-file while still printing to
    # the console window, so the turn log is visible live (and works headless).
    if args.log_file:
        try:
            _lf = open(args.log_file, "w", encoding="utf-8", buffering=1)

            class _Tee:
                def __init__(self, *streams):
                    self._streams = streams

                def write(self, s):
                    for st in self._streams:
                        try:
                            st.write(s)
                        except Exception:
                            pass
                    return len(s)

                def flush(self):
                    for st in self._streams:
                        try:
                            st.flush()
                        except Exception:
                            pass

            sys.stdout = _Tee(sys.__stdout__, _lf)
            sys.stderr = _Tee(sys.__stderr__, _lf)
        except Exception as _e:
            print(f"[!] could not open --log-file {args.log_file}: {_e}",
                  file=sys.stderr)

    ollama = None
    if not args.dry_run:
        if not args.model:
            print("[!] No model specified. Set AGENT_MODEL in agent.env, or pass "
                  "--model <name>, or use --dry-run.", file=sys.stderr)
            return 2
        ollama = OllamaClient(model=args.model, host=args.ollama_host,
                              num_ctx=args.num_ctx, allow_think=args.think,
                              timeout=args.llm_timeout)
        if not ollama.is_up():
            print(
                f"[!] Ollama not reachable at {args.ollama_host}. "
                f"Start it (ollama serve) or use --dry-run.",
                file=sys.stderr,
            )
            return 2
        maxctx = ollama.context_size()
        args.vision = "vision" in ollama.capabilities()
        print(f"[+] Model '{args.model}': vision={'yes' if args.vision else 'no'} "
              "(screenshot tool " + ("available)" if args.vision else "disabled)"))
        print(f"[+] Model '{args.model}': max context {maxctx or '?'} tokens; "
              f"using num_ctx={args.num_ctx} (full prompt must fit here or it is "
              f"silently truncated).")

    # Make sure the game is running (launch it if needed).
    try:
        exult_proc = ensure_exult_running(args)
    except Exception as e:
        print(f"[!] {e}", file=sys.stderr)
        return 3

    if args.inspector:
        # Remote inspector: same interface as the tkinter window, but served
        # over HTTP so a browser on another machine (e.g. a Windows box) can
        # watch. Runs the server on its own thread; the game loop runs normally.
        from inspector_server import InspectorServer
        window = InspectorServer(host=args.inspector_host, port=args.inspector_port)
        window.start()
        if args.throttle_ms:
            window._remote_throttle(args.throttle_ms)
        run_loop(args, window, ollama)
    else:
        window = ThoughtsWindow()
        if args.show_thoughts:
            window.start()

        try:
            if window.available and args.show_thoughts:
                # Tkinter must own the main thread; run the game loop in a worker.
                worker = threading.Thread(target=run_loop, args=(args, window, ollama), daemon=True)
                worker.start()
                window.mainloop()
            else:
                run_loop(args, window, ollama)
        finally:
            # Only shut down Exult if WE launched it. run_loop already issued a
            # final in-game save before disconnecting; give it a moment to flush.
            if exult_proc is not None:
                print("[+] Shutting down the Exult instance we launched (progress saved)...")
                time.sleep(2.0)
                try:
                    exult_proc.terminate()
                except Exception:
                    pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
