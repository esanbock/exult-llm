#!/usr/bin/env python3
"""manual_model.py - stand in for the Ollama model, so a person (or another
agent) can play through the driver with EXACTLY the perception and tools the
LLM gets: same prompt, same actions, same memory, same stream overlay.

  serve                 fake Ollama on 127.0.0.1:11435; each /api/chat request
                        is parked in $DIR/pending.json until a reply is written
  turn ['<reply json>'] send the reply for the parked prompt (if given), then
                        wait for the next prompt and print a compact view of it
      --keys a,b,c      also print these keys of the state in full
      --full            print the whole per-turn state
      --system          print the system prompt

Run the driver against it:
  ./start_all.sh -- --model manual --ollama-host http://127.0.0.1:11435 \
                    --llm-timeout 3600
"""
import base64
import json
import os
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIR = os.environ.get("MANUAL_MODEL_DIR") or (
    os.path.join(tempfile.gettempdir(), "exult_llm", "manual") if os.name == "nt"
    else "/tmp/exult_llm/manual")
PORT = int(os.environ.get("MANUAL_MODEL_PORT", "11435"))
PENDING = os.path.join(DIR, "pending.json")

# Shown in full by default; the rest is summarised (ask with --keys/--full).
_SHOW = ("room_description", "you_appear_to_be_in", "nearby", "party", "objects",
         "doors", "npc_text", "parting_words", "answers", "ambient_speech", "alert",
         "NO_PROGRESS_WARNING", "HUNGER_WARNING", "story_so_far_update_due",
         "you_are_in_or_at", "people_here",
         "look_description", "examined", "local_map", "area_map", "recalled",
         "quest_detail", "buildings_nearby", "leads_to_follow", "quests")


def _write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    # Windows refuses to replace a file while the other side has it open.
    for attempt in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.05)


class Handler(BaseHTTPRequestHandler):
    seq = 0

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"models": [{"name": "manual"}]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path.endswith("/api/show"):
            self._send({"capabilities": ["completion", "vision"],
                        "model_info": {"manual.context_length": 200000}})
            return
        Handler.seq += 1
        seq = Handler.seq
        msgs = req.get("messages") or []
        system = next((m.get("content", "") for m in msgs if m.get("role") == "system"), "")
        um = next((m for m in msgs if m.get("role") == "user"), {})
        shots = []
        for i, img in enumerate(um.get("images") or []):
            p = os.path.join(DIR, f"shot_{seq}_{i}.png")
            with open(p, "wb") as f:
                f.write(base64.b64decode(img))
            shots.append(p)
        _write(PENDING, json.dumps({"seq": seq, "system": system,
                                    "user": um.get("content", ""), "images": shots}))
        rp = os.path.join(DIR, f"reply_{seq}.txt")
        while not os.path.exists(rp):
            time.sleep(0.2)
        with open(rp, encoding="utf-8") as f:
            content = f.read()
        self._send({"message": {"role": "assistant", "content": content},
                    "prompt_eval_count": (len(system) + len(um.get("content", ""))) // 4,
                    "eval_count": len(content) // 4})


def serve():
    os.makedirs(DIR, exist_ok=True)
    for f in os.listdir(DIR):
        os.remove(os.path.join(DIR, f))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


def _pending():
    try:
        with open(PENDING, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _short(v, n=160):
    s = v if isinstance(v, str) else json.dumps(v)
    return s if len(s) <= n else s[:n] + f"... [{len(s)} chars]"


def show(p, keys=(), full=False, system=False):
    if system:
        print(p["system"])
        return
    user = p["user"]
    print(f"--- prompt #{p['seq']} ---")
    try:
        end = user.rindex("}") + 1
        v, tail = json.loads(user[:end]), user[end:].strip()
    except Exception:
        print(user)          # not the game state (e.g. a chat question)
        return
    if full:
        print(user)
        return
    pl = v.get("player") or {}
    print(f"turn {v.get('turn')}  pos ({pl.get('tx')},{pl.get('ty')},{pl.get('tz')})  "
          f"hp {pl.get('hp')}/{pl.get('max_hp')}  gold {pl.get('gold')}  food {pl.get('food')}  "
          f"{v.get('time_of_day')} h{v.get('hour')}  combat={v.get('in_combat')}  "
          f"conv={v.get('conversation_in_progress')}/{v.get('conversation_active')}  "
          f"no-progress {v.get('turns_since_progress')}")
    for k in ("music_changed", "enemies", "fight", "health_changed"):
        for b in v.get(k) or []:
            print(k.upper().replace("HEALTH_CHANGED", "HEALTH") + ":", b)
    if v.get("under_sail"):
        print("UNDER SAIL:", v["under_sail"])
    if v.get("standing_by"):
        print("STANDING_BY:", v["standing_by"])
    if v.get("wounded"):
        print("WOUNDED:", v["wounded"])
    if v.get("poisoned"):
        print("POISONED:", v["poisoned"])
    if v.get("hungry"):
        print("HUNGRY:", v["hungry"])
    if pl.get("spells"):
        print("mana:", pl.get("mana"), "| spells:", "; ".join(pl["spells"]))
    print("carrying:", ", ".join(pl.get("carrying") or []), "| worn:", pl.get("worn"))
    conv = bool(v.get("conversation_in_progress"))
    base = (("npc_text", "answers", "not_yet_asked_this_npc", "already_asked_this_npc",
             "number_question", "my_notes_on_them", "recalled", "story_so_far_update_due",
             "alert", "ambient_speech") if conv else _SHOW)
    for k in list(base) + [k for k in keys if k not in base]:
        val = v.get(k)
        if val in (None, [], {}, ""):
            continue
        if isinstance(val, list) and val and isinstance(val[0], (dict, list)):
            print(f"{k}:")
            for it in val:
                print("   ", json.dumps(it))
        elif isinstance(val, list):
            print(f"{k}:")
            for it in val:
                print("   ", it)
        else:
            print(f"{k}: {val if isinstance(val, str) else json.dumps(val, indent=1, ensure_ascii=False)}")
    if conv:
        return
    if v.get("story_so_far"):
        print("story_so_far:", v["story_so_far"])
    al = v.get("action_log") or []
    if al:
        print(f"action_log (last 4 of {len(al)}):")
        for line in al[-4:]:
            print("   ", line)
    rest = [k for k in v if k not in _SHOW and k not in keys and k not in (
        "player", "turn", "turns_since_progress", "time_of_day", "hour", "is_night",
        "in_combat", "conversation_in_progress", "conversation_active", "quests",
        "story_so_far", "action_log")]
    print("other keys:", ", ".join(f"{k}[{len(json.dumps(v[k]))}]" for k in rest))
    if tail:
        print("TAIL:", tail)
    if p.get("images"):
        print("IMAGES:", p["images"])


def turn(argv):
    keys, full, system, reply = [], False, False, None
    it = iter(argv)
    for a in it:
        if a == "--keys":
            keys = next(it).split(",")
        elif a == "--full":
            full = True
        elif a == "--system":
            system = True
        else:
            reply = a
    p = _pending()
    if reply is not None:
        if not p or os.path.exists(os.path.join(DIR, f"reply_{p['seq']}.txt")):
            print("no unanswered prompt to reply to")
            return 1
        json.loads(reply)    # must be valid JSON, like the model's reply
        _write(os.path.join(DIR, f"reply_{p['seq']}.txt"), reply)
        last = p["seq"]
        t0 = time.time()
        while time.time() - t0 < 480:      # a long walk is one turn
            p = _pending()
            if p and p["seq"] > last:
                break
            time.sleep(0.2)
        else:
            print("no new prompt within 480s (is the driver running?)")
            return 1
    if not p:
        print("no prompt yet")
        return 1
    show(p, keys, full, system)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve()
    elif len(sys.argv) > 1 and sys.argv[1] == "turn":
        sys.exit(turn(sys.argv[2:]))
    else:
        print(__doc__)
