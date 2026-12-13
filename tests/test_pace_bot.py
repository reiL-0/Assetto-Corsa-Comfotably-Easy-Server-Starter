"""The pace bot (ops/pace_bot.py): the .ai reader and the movement it makes for wait / lead / in, on a made-up circuit (no server, no website)."""
import importlib.util
import pytest
import math
import struct
import time
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("pace_bot", Path(__file__).resolve().parent.parent / "ops" / "pace_bot.py")
pb = importlib.util.module_from_spec(_spec)
sys.modules["pace_bot"] = pb
_spec.loader.exec_module(pb)

R = 100.0


def write_ai(path: Path, pts):
    out, run = b"", 0.0
    for i, p in enumerate(pts):
        run += math.dist(pts[i - 1], p) if i else 0.0
        out += struct.pack("<4fi", p[0], p[1], p[2], run, i)
    path.write_bytes(struct.pack("<4i", 7, len(pts), 0, 0) + out)


def arc(r, a0, a1, n):
    return [(r * math.cos(a0 + (a1 - a0) * i / (n - 1)), 0.0, r * math.sin(a0 + (a1 - a0) * i / (n - 1))) for i in range(n)]


def make(tmp_path):
    write_ai(tmp_path / "fast_lane.ai", arc(R, 0, 2 * math.pi * 399 / 400, 400))      # a closed circle, 628 m
    write_ai(tmp_path / "pit_lane.ai", arc(R - 4, -0.3, 0.3, 40))                      # the pit lane: an arc inside it across the line
    return pb.PaceBot(pb.Spline.load(tmp_path / "fast_lane.ai", True), pb.Spline.load(tmp_path / "pit_lane.ai", False))


def run(bot, seconds, mode, kmh, laps=None, dt=1 / 18):
    for _ in range(int(seconds / dt)):
        lap = bot.step(dt, mode, kmh)
        if lap and laps is not None:
            laps.append(lap)
        assert not bot.in_pit or bot.top <= pb.PIT_KMH + 1e-6, "above the pit lane speed in the pit lane"


def test_spline_reads_the_game_format(tmp_path):
    bot = make(tmp_path)
    assert abs(bot.fast.total - 2 * math.pi * R) < 2 and bot.fast.closed and not bot.pit.closed
    assert bot.in_pit and bot.parked and 0 < bot.entry < bot.fast.total and bot.exit < bot.entry   # in the box; it comes in before the line and out after it


def test_waits_leads_and_comes_in(tmp_path):
    bot = make(tmp_path)
    run(bot, 10, "wait", 0)
    assert bot.parked and bot.in_pit and abs(bot.s - bot.box) < 1, "it waits in its box"
    run(bot, 5, "lead", 100)
    assert 24 <= bot.top <= 26, "speeds up 5 km/h per second, no jump"
    laps = []
    run(bot, 120, "lead", 100, laps)
    assert not bot.in_pit and abs(bot.top - 100) < 1e-6
    assert len(laps) >= 3 and all(abs(ms - 2 * math.pi * R / (100 / 3.6) * 1000) < 700 for ms in laps), laps   # the lap time of 100 km/h, the out lap not counted
    run(bot, 120, "in", 100)
    assert bot.in_pit and bot.parked and bot.top == 0 and abs(bot.s - bot.box) < 1, "back in the pit lane, parked at its box"


def test_the_website_contract_the_hub_uses(tmp_path):
    """Link reads {"pacecar": {car, kmh, mode}} and is the pace car only when `car` is its own slot; it reports the pit lane the way the hub does."""
    import http.server
    import threading
    seen, state = [], {"pacecar": {"car": 3, "kmh": 90, "mode": "lead"}}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = json_dumps(state) if self.path.startswith("/api/csp/state") else b""
            self.send_response(200 if body else 204)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    import json
    json_dumps = lambda o: json.dumps(o).encode()
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    bot = make(tmp_path)
    d = type("D", (), {"session_id": 3, "name": "Pace Car"})()
    link = pb.Link(f"http://127.0.0.1:{srv.server_port}", 7, bot, d)
    link.poll_once()
    assert (link.mode, link.kmh) == ("lead", 90.0)
    assert "/api/csp/state?server=7" in seen and "/api/csp/pit?server=7&slot=3&name=Pace+Car&pit=1" in seen   # parked in the pit lane = pit=1
    d.session_id = 4   # another car is the pace car: this one waits
    link.poll_once()
    assert (link.mode, link.kmh) == ("wait", 0.0)
    srv.shutdown()


def test_find_ai_prefers_the_managers_copy_then_the_layout(tmp_path):
    for sub in ("ai", "gp/ai"):
        (tmp_path / "tracks/t" / sub).mkdir(parents=True)
        for n in ("fast_lane.ai", "pit_lane.ai"):
            (tmp_path / "tracks/t" / sub / n).write_bytes(b"")
    assert pb.find_ai(str(tmp_path), "t", "gp") == tmp_path / "tracks/t/gp/ai"
    assert pb.find_ai(str(tmp_path), "t", "") == tmp_path / "tracks/t/ai"
    kept = tmp_path / "lines/t/gp"   # what the manager keeps when the track is uploaded: first
    kept.mkdir(parents=True)
    (kept / "fast_lane.ai").write_bytes(b"")
    assert pb.find_ai(str(tmp_path), "t", "gp", str(tmp_path / "lines")) == tmp_path / "tracks/t/gp/ai", "one line alone is not a pair"
    (kept / "pit_lane.ai").write_bytes(b"")
    assert pb.find_ai(str(tmp_path), "t", "gp", str(tmp_path / "lines")) == kept
    try:
        pb.find_ai("", "t", "gp", "")
    except FileNotFoundError as e:
        assert "--lines" in str(e)
    else:
        raise AssertionError("with nowhere to look it says so")


def test_the_bot_joins_the_real_acserver_and_drives_its_line(tmp_path):
    """In the local simulator: it takes its slot, reads the track's ai lines from the content, leaves the pit lane and keeps the server's connection."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_fake_client as tf
    rig = tf.Rig(tmp_path)
    try:
        ai = rig.dir / "content/tracks/magione/ai"
        ai.mkdir(parents=True)
        make(ai)
        d = tf.fc.FakeDriver("127.0.0.1", tf.GAME, guid=tf.GUIDS[0], name="Pace Car").connect()
        found = pb.find_ai(str(rig.dir / "content"), d.track, d.track_config)
        bot = pb.PaceBot(pb.Spline.load(found / "fast_lane.ai", True), pb.Spline.load(found / "pit_lane.ai", False))
        link = pb.Link("http://127.0.0.1:9", 1, bot, d)   # (no website: the state is set by hand)
        link.cmd = ("lead", 120.0)
        start = bot.pose()[:3]
        t = pb.threading.Thread(target=pb.drive, args=(d, bot, link), daemon=True)
        t.start()
        time.sleep(4)
        assert not any(k == "closed" for _, k, _ in d.events), "the server kept the connection"
        assert bot.top > 15 and math.dist(start, bot.pose()[:3]) > 5, "it moved"
        d.disconnect()
        t.join(3)
    finally:
        rig.close()


def test_the_pit_entry_is_not_missed_when_the_same_step_crosses_the_line(tmp_path):
    bot = make(tmp_path)
    assert bot.entry > bot.fast.total - 60   # the pit lane is entered before the line
    bot.path, bot.parked, bot.s, bot.top = "fast", False, bot.entry - 0.5, 100.0
    bot.step(1.0, "in", 100)   # 27 m in one step: over the entry, the line and after it
    assert bot.in_pit, "it turned in"
    bot.path, bot.s, bot.top = "fast", bot.fast.total - 0.5, 100.0   # the entry is already behind it... and the line is next
    bot.entry, bot.exit = 5.0, 1.0   # (an entry just after the line)
    bot.step(1.0, "in", 100)
    assert bot.in_pit, "entry after the line, crossed in the same step"


def test_asked_to_come_in_after_its_box_it_stops_where_it_is(tmp_path):
    bot = make(tmp_path)
    run(bot, 3, "lead", 100)
    assert bot.in_pit and bot.s > bot.box - 1
    bot.s = bot.box + 10
    before = bot.s
    run(bot, 20, "in", 100)
    assert bot.parked and bot.in_pit and bot.s - before < 5, "no jump back to the box"


def test_the_website_failing_keeps_the_order_and_ten_failures_send_it_in(tmp_path):
    bot = make(tmp_path)
    d = type("D", (), {"session_id": 3, "name": "P"})()
    link = pb.Link("http://127.0.0.1:9", 1, bot, d)   # nothing listens there
    link.cmd = ("lead", 100.0)
    for _ in range(9):
        link.poll_once()
    assert link.cmd == ("lead", 100.0), "it keeps leading while the website is out"
    link.poll_once()
    assert link.cmd == ("in", 0.0), "and after 10 failures it comes in"
    bot.path, bot.parked, bot.top = "fast", False, 0.0
    bot.step(1.0, "wait", 0.0)
    assert bot.top > 0, "on the track and not leading it goes in at the pit speed, it does not stop"


def test_no_pit_lane_or_a_short_file_is_not_a_line(tmp_path):
    (tmp_path / "x.ai").write_bytes(b"\x07")
    for f in ("x.ai", "missing.ai"):
        try:
            pb.Spline.load(tmp_path / f, True)
        except (ValueError, OSError):
            continue
        raise AssertionError("it should refuse " + f)


def test_a_garbled_answer_counts_as_a_failure(tmp_path):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"pacecar": {"car": 3, "kmh": "fast", "mode": "lead"}}' if self.path.startswith("/api/csp/state") else b""
            self.send_response(200 if body else 204)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    bot, d = make(tmp_path), type("D", (), {"session_id": 3, "name": "P"})()
    link = pb.Link(f"http://127.0.0.1:{srv.server_port}", 1, bot, d)
    link.cmd = ("lead", 100.0)
    for _ in range(10):
        link.poll_once()
    assert link.cmd == ("in", 0.0), "ten unreadable answers in a row = the website is out"
    srv.shutdown()


def test_the_bot_is_on_the_server_only_when_the_session_names_it(tmp_path):
    import http.server
    import json
    import threading
    state = {"pace_source": "bot", "pacecar": {"car": 3, "kmh": 90, "mode": "lead"}}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(state).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    assert pb.wanted(base, 1)
    for other in ("real", "off"):
        state["pace_source"] = other
        assert not pb.wanted(base, 1), other
    del state["pace_source"]
    assert pb.wanted(base, 1), "an older manager that does not say: the bot was deployed on purpose"
    state["running"] = False
    assert not pb.wanted(base, 1), "the server is hibernated: the bot stays out (it would keep it awake)"
    state["running"] = True
    assert pb.wanted(base, 1)
    srv.shutdown()
    assert not pb.wanted(base, 1), "the website out: it does not join"
    bot, d = make(tmp_path), type("D", (), {"session_id": 3, "name": "P"})()
    link = pb.Link(base, 1, bot, d)
    assert link.want


def test_the_bot_reads_both_lines_from_one_folder(tmp_path):
    kept = tmp_path / "lines" / "t" / "gp"
    kept.mkdir(parents=True)
    make(kept)
    bot = pb.load_lines("", "t", "gp", str(tmp_path / "lines"))
    assert bot.fast.closed and not bot.pit.closed
    try:
        pb.load_lines("", "t", "other", str(tmp_path / "lines"))
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("a track without lines does not start")


def test_the_box_is_beside_the_pit_lane_line_on_the_left(tmp_path):
    """Measured on a real client (Imola): the box is 5.1 m to the LEFT of the pit line, and the line is the street. Parked it sits at the offset; far from the box it is on the line."""
    bot = make(tmp_path)
    on_line = bot.pose()
    bot.box_offset = 5.0
    x, y, z, yaw, _, _ = bot.pose()
    dx, dz = x - on_line[0], z - on_line[2]
    assert abs(math.hypot(dx, dz) - 5.0) < 1e-6
    assert abs(dx * math.sin(yaw) + dz * math.cos(yaw)) < 1e-6, "sideways, not along the line"
    assert dx * math.cos(yaw) - dz * math.sin(yaw) < 0, "the left of the direction of travel (x right, z ahead): (-cos yaw, +sin yaw)"
    bot.s = bot.box + pb.BOX_SLIDE + 1
    far = bot.pose()
    bot.box_offset = 0.0
    assert far[:3] == bot.pose()[:3], "away from the box it is on the line"


def test_find_ai_with_the_csp_required_track_name(tmp_path):
    """With CSP required (a hosted client) the acServer says TRACK = csp/<build>/../<track>: the lines are still looked up under the plain folder name."""
    kept = tmp_path / "lines" / "imola" / "-"
    kept.mkdir(parents=True)
    (kept / "fast_lane.ai").write_bytes(b"x")
    (kept / "pit_lane.ai").write_bytes(b"x")
    assert pb.find_ai("", "csp/3898/../imola", "", str(tmp_path / "lines")) == kept
    assert pb.find_ai("", "csp/3898/../opts/../imola", "", str(tmp_path / "lines")) == kept
    for bad in ("csp/3898/../..", "../../etc", "a/b", "..", ""):
        with pytest.raises(FileNotFoundError):
            pb.find_ai("", bad, "", str(tmp_path / "lines"))


def test_a_rolling_start_is_led_from_the_grid_slot_and_its_first_crossing_is_no_lap(tmp_path):
    """2026-11-30 staging: leading the rolling start from its box, the pace car was still in the pit lane when the field (on the grid just behind the line) crossed it: the formation ended in 20 s.
    The game puts every car on its grid slot at a race start; the manager gives the pace car the pole."""
    bot = make(tmp_path)
    bot.grid(0)
    assert bot.path == "fast" and bot.parked and bot.top == 0.0 and bot.s == bot.fast.total - pb.GRID_GAP_M - 6.0, "on the pole, just behind the line, still"
    bot.grid(2)
    assert bot.s == bot.fast.total - 3 * pb.GRID_GAP_M - 6.0
    bot.grid(0)
    laps = [bot.step(0.1, "lead", 120.0) for _ in range(100)]   # 10 s at the head of the field: it crosses the line (18 m ahead), less than a lap of the 628 m circle
    assert bot.laps == 1 and not any(laps), "the crossing from the grid starts lap 1: it is no lap"
    assert not bot.in_pit and bot.top > 0


def test_only_a_rolling_start_just_begun_takes_the_pace_car_from_its_box_to_the_grid(tmp_path):
    bot = make(tmp_path)
    ok = lambda **k: pb.leads_from_grid(bot, **{"mode": "lead", "session_type": pb.fc.RACE, "since": 100.0, "now": 105.0, "slot": 0, **k})
    assert ok(), "a race that began 5 s ago asks it to lead: to the pole"
    assert not ok(mode="wait"), "a standing start: it stays in its box (on the grid it would be a stopped car)"
    assert not ok(session_type=pb.fc.PRACTICE), "not a race"
    assert not ok(since=None), "it joined a race already running: never jumps to the grid"
    assert not ok(now=100.0 + pb.GRID_JOIN_S), "too long after the start"
    assert not ok(slot=None), "no slot known"
    bot.step(1.0, "lead", 80.0)
    bot.step(1.0, "in", 0.0)   # it moved along the pit lane and stopped there: not its box
    assert bot.in_pit and not ok(), "stopped elsewhere in the pit lane: no jump"


def test_the_pit_report_is_said_when_it_changes_and_a_yes_is_repeated(tmp_path, monkeypatch):
    """Two requests a second per bot were mostly repeats: a "no" is said once, a "yes" often enough for the manager not to forget it (4 s), a failed one again at once."""
    now, sent, fail = [100.0], [], [False]
    monkeypatch.setattr(pb, "time", type("T", (), {"monotonic": staticmethod(lambda: now[0])}))
    bot, d = make(tmp_path), type("D", (), {"session_id": 3, "name": "P"})()
    link = pb.Link("http://x", 1, bot, d)

    def get(path):
        if "/api/csp/pit" not in path:
            return b'{"pacecar": null}'
        if fail[0]:
            raise OSError("down")
        sent.append((now[0], int(path[-1])))
        return b""

    link._get = get

    def polls(n):
        for _ in range(n):
            link.poll_once()
            now[0] += 1.0

    assert bot.in_pit
    polls(8)
    assert [p for _, p in sent] == [1, 1, 1, 1] and all(b - a <= pb.PIT_REFRESH for (a, _), (b, _) in zip(sent, sent[1:])), sent
    sent.clear()
    bot.s, bot.parked = 0.0, False
    type(bot).in_pit, original = property(lambda self: False), type(bot).in_pit
    try:
        fail[0] = True
        polls(2)
        fail[0] = False
        polls(10)
        assert [p for _, p in sent] == [0, 0, 0], "out of the pits: said three times (one may be dropped), after the failures"
    finally:
        type(bot).in_pit = original


def test_it_parks_in_the_box_of_its_slot_beside_the_pit_lane(tmp_path):
    """Production parked every bot on the middle of the pit line (the street). With the track's AC_PIT_N it stands exactly there, and leaves and comes back through it."""
    bot = make(tmp_path)
    s = bot.pit.total * 0.3
    x, y, z, yaw = bot.pit.at(s)
    box = (x - 6.0 * math.cos(yaw), z + 6.0 * math.sin(yaw))   # 6 m to the left of the line
    bot.use_box(*box)
    assert abs(bot.s - s) < 0.5 and abs(bot.box_offset - 6.0) < 0.1
    assert math.dist((bot.pose()[0], bot.pose()[2]), box) < 0.2, "parked in the box, not on the street"
    run(bot, 40, "lead", 100)
    run(bot, 120, "in", 100)
    assert bot.parked and bot.in_pit and bot.s == bot.box and math.dist((bot.pose()[0], bot.pose()[2]), box) < 0.2, bot.pose()
    bot.parked, bot.s, bot.top = False, bot.box - 1.0, 80.0
    bot.step(1.0, "in", 100)   # one long step over the box
    assert bot.parked and bot.s == bot.box
    for end in (bot.pit.pts[0], bot.pit.pts[-1]):
        with pytest.raises(ValueError):
            bot.use_box(end[0], end[2])
    with pytest.raises(ValueError):
        bot.use_box(x + 500, z + 500)


def test_without_a_box_for_its_slot_it_stays_out(tmp_path):
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "-.json").write_text('{"3": [1.0, 2.0, 3.0]}')
    assert pb.load_box(str(tmp_path), "t", "", 3) == (1.0, 3.0)
    assert pb.load_box(str(tmp_path), "csp/3898/../t", "", 3) == (1.0, 3.0)
    for track, slot in (("t", 4), ("other", 3), ("..", 3)):
        with pytest.raises(pb.NoBox):
            pb.load_box(str(tmp_path), track, "", slot)
    (tmp_path / "t" / "-.json").write_text('{"3": [1' + "0" * 400 + ', 2, 3]}')
    with pytest.raises(pb.NoBox):
        pb.load_box(str(tmp_path), "t", "", 3)


def test_the_pit_boxes_come_out_of_the_kn5_with_the_matrices_of_their_parents(tmp_path):
    from app import kn5map

    def name(s):
        return struct.pack("<i", len(s)) + s.encode()

    def dummy(n, pos, children=b"", count=0):
        m = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, pos[0], pos[1], pos[2], 1.0]
        return struct.pack("<i", 1) + name(n) + struct.pack("<i", count) + b"\x01" + struct.pack("<16f", *m) + children

    f = tmp_path / "t.kn5"
    f.write_bytes(b"sc6969" + struct.pack("<iiii", 6, 0, 0, 0) + dummy("root", (100, 0, 0), dummy("AC_PIT_2", (1, 2, 3)) + dummy("AC_START_0", (0, 0, 0)), 2))
    pits = {}
    kn5map.read_triangles(f, (), (0.0, 0.0, 10.0), pits=pits)
    assert pits == {2: [101.0, 2.0, 13.0]}


def test_coming_in_it_never_slows_down_in_a_step_and_stops_without_a_jump(tmp_path):
    """The hub's pace car went from the pace to the pit speed at the entry and from a crawl to 0 at its box in ONE step: a dead stop for the cars behind."""
    bot = make(tmp_path)
    run(bot, 60, "lead", 200)   # (up to 180 km/h at 5 km/h per second: far above the pit speed)
    dt, prev, worst, last_moving = 1 / 18, bot.top, 0.0, None
    for _ in range(int(180 / dt)):
        bot.step(dt, "in", 200)
        worst = max(worst, prev - bot.top)
        if bot.top > 0:
            last_moving = bot.top
        prev = bot.top
        if bot.parked:
            break
    assert bot.in_pit and bot.parked
    assert worst <= pb.BRAKE_MAX * dt + 1e-9, f"slowed {worst * 18:.1f} km/h in one second"
    assert last_moving <= 2.0, f"stopped from {last_moving:.1f} km/h at once"


def test_the_pace_car_sends_its_headlights_on():
    d = pb.fc.FakeDriver("127.0.0.1", 1, guid=1, name="PC")
    assert d._pedals()[0] & 0x20 == 0
    d.lights = True
    sent = []
    d.udp = type("U", (), {"send": lambda self, b: sent.append(b)})()
    d.update()
    assert struct.unpack_from("<I", sent[0], 1 + 1 + 4 + 36 + 4 + 2 + 2 + 1)[0] & 0x20, "status bit 0x20 = LightsOn"


def test_password_from_the_environment_not_the_command_line():
    """A command line is world-readable (ps): the services hand the password in PACE_PASSWORD."""
    src = (Path(__file__).resolve().parent.parent / "ops" / "pace_bot.py").read_text()
    assert 'default=os.environ.get("PACE_PASSWORD", "")' in src


def test_the_bot_takes_the_password_from_the_servers_cfg_not_from_its_env(tmp_path):
    cfg = tmp_path / "instances" / "6" / "cfg"
    cfg.mkdir(parents=True)
    lines = str(tmp_path / "pace_lines")
    assert pb.server_password(lines, 6, "old") == "old", "no cfg: the --password given"
    (cfg / "server_cfg.ini").write_text("[SERVER]\nCARS=a;b\nPASSWORD=new pw\n")
    assert pb.server_password(lines, 6, "old") == "new pw"
    (cfg / "server_cfg.ini").write_text("[SERVER]\nPASSWORD=\n")
    assert pb.server_password(lines, 6, "old") == "", "an open server: no password, whatever the env says"
    assert pb.server_cars(lines, 6) == []


def test_join_asks_with_the_cfg_password(tmp_path, monkeypatch):
    cfg = tmp_path / "instances" / "6" / "cfg"
    cfg.mkdir(parents=True)
    (cfg / "server_cfg.ini").write_text("CARS=a\nPASSWORD=right\n")
    seen = []

    class D:
        def __init__(self, *a, **k): seen.append(k["password"])
        def connect(self): return self

    monkeypatch.setattr(pb.fc, "FakeDriver", D)
    args = type("A", (), dict(host="h", port=1, guid=1, name="n", car="a", tyre="", lines=str(tmp_path / "pace_lines"), server=6, password="stale"))()
    pb.join(args, "")
    assert seen == ["right"]


def test_curvature_sign_and_size():
    """A circle of 100 m radius turning left (yaw falls) reads +0.01 1/m; the same turning right reads -0.01; a straight reads 0."""
    import math
    for sgn in (1, -1):
        pts = [(100 * math.sin(-sgn * i * 0.015), 0.0, 100 * math.cos(-sgn * i * 0.015)) for i in range(420)]
        c = pb.Spline(pts, False).curvature(300.0)
        assert abs(c - sgn * 0.01) < 0.002, (sgn, c)
    assert pb.Spline([(0.0, 0.0, float(i)) for i in range(100)], False).curvature(50.0) == 0.0


def test_the_pace_car_slows_for_corners_whatever_the_pace_asks(tmp_path):
    """A pace car that drove the manager's 100 km/h through a 20 m radius corner (an F1 takes a chicane at 70) was the bug: its corner speed comes from the line, braking included."""
    tight = pb.Spline(arc(20.0, 0, 2 * math.pi * 399 / 400, 400), True)
    prof = pb.corner_profile(tight)
    assert max(prof) < 55 and min(prof) > 40, (min(prof), max(prof))   # sqrt(9 * 20) = 13.4 m/s = 48 km/h all round
    bot = make(tmp_path)   # R = 100 m: sqrt(9 * 100) = 108 km/h
    bot.path, bot.parked, bot.s = "fast", False, 100.0
    assert 100 < bot.corner_cap() < 115
    assert bot.corner_cap() < 200, "a pace of 200 km/h is held to the corner speed"
    # braking: a straight followed by a tight corner must start slowing BEFORE it, at the rate the car can really slow down
    pts = [(0.0, 0.0, float(z)) for z in range(0, 600, 2)] + [(20 * (1 - math.cos(a)), 0.0, 600 + 20 * math.sin(a)) for a in [i * 0.1 for i in range(0, 63)]]   # a straight, then a 20 m radius turn that starts along it
    line = pb.Spline(pts, False)
    p = pb.corner_profile(line)
    ds = line.total / int(line.total / pb.CORNER_SAMPLE_M)
    i_corner = 300 + 8
    assert p[i_corner] < 55 and p[i_corner - 40] > p[i_corner - 10] > p[i_corner], "it brakes along the way in, not at the corner"
    a_brake = pb.PC_DOWN / 3.6 * 0.9
    for a, b in zip(p[:i_corner], p[1:i_corner + 1]):
        assert (a / 3.6) ** 2 - (b / 3.6) ** 2 <= 2 * a_brake * ds + 1e-6, "never asks for more braking than the car's slowing rate"
