-- Runs the pit box patch on a FAKE memory laid out like acs.exe's objects: luajit test_pitbox.lua
package.path = arg[0]:gsub("[^/]*$", "") .. "?.lua;" .. package.path
local ffi = require('ffi')
local P = require('pitbox')
-- The numbers below are typed from Ghidra's output on acs.exe + acs.pdb (docs/pit-box-patch.md), NOT read from the module: a wrong offset in pitbox.lua must make this test fail.
local O = { sim_client = 0x1c8, sim_pitstop = 0x1d0, sim_cars = 0x208, client_session_id = 0x440, avatar_net = 0x1008, avatar_pit = 0x1078, avatar_physics = 0x1168, net_session_id = 0x78, car_pit = 0x3a90, pitstop_pos = 0xe0 }
local R = { sim = 0x4d8010, car_avatar = 0x4be5e8, car = 0x4f6eb0, pit_stop = 0x4b7950, client = 0x4a90b8 }

local function fresh()
  local heap = ffi.new('uint64_t[?]', 32768)   -- 256 KB, 8-aligned
  local H = tonumber(ffi.cast('uintptr_t', heap))
  local pe = ffi.new('uint8_t[?]', 0x400)       -- a fake PE header
  local base = tonumber(ffi.cast('uintptr_t', pe))
  ffi.cast('uint8_t*', pe)[0x3c] = 0x80; ffi.cast('uint8_t*', pe)[0x3d] = 0
  ffi.cast('uint32_t*', pe + 0x80 + 8)[0] = 0x5a55e7a8
  ffi.cast('uint32_t*', pe + 0x80 + 24 + 56)[0] = 0x15e1000
  local function w64(a, v) ffi.cast('uint64_t*', ffi.cast('uint8_t*', a))[0] = v end
  local at = { sim = H, client = H + 0x400, pitstop = H + 0x1000, car = H + 0x2000 }
  local av = { H + 0x4000, H + 0x5400, H + 0x6800 }   -- three CarAvatars (4768 bytes each)
  local net = { 0, H + 0x7e00, H + 0x8000 }            -- the local one has no NetCarStateProvider
  local slots = { 5, 2, 7 }                            -- local = 5
  w64(at.sim, base + R.sim); w64(at.client, base + R.client); w64(at.pitstop, base + R.pit_stop); w64(at.car, base + R.car)
  w64(at.sim + O.sim_client, at.client); w64(at.sim + O.sim_pitstop, at.pitstop)
  local vec = H + 0x9000
  w64(at.sim + O.sim_cars, vec); w64(at.sim + O.sim_cars + 8, vec + 24)
  ffi.cast('uint8_t*', at.client)[O.client_session_id] = slots[1]
  for i = 1, 3 do
    w64(vec + (i - 1) * 8, av[i]); w64(av[i], base + R.car_avatar)
    w64(av[i] + O.avatar_net, net[i])
    if net[i] ~= 0 then ffi.cast('uint8_t*', net[i])[O.net_session_id] = slots[i] end
    local m = ffi.cast('float*', ffi.cast('uint8_t*', av[i] + O.avatar_pit))   -- the box of slot s: identity-ish matrix, position (s*10, 0, s*100)
    for k = 0, 15 do m[k] = 0 end
    m[0], m[5], m[10], m[15] = 1, 1, 1, 1; m[12], m[13], m[14] = slots[i] * 10, 0, slots[i] * 100
  end
  w64(av[1] + O.avatar_physics, at.car)
  local mine = ffi.cast('float*', ffi.cast('uint8_t*', at.car + O.car_pit)); for k = 0, 15 do mine[k] = ffi.cast('float*', ffi.cast('uint8_t*', av[1] + O.avatar_pit))[k] end
  local ps = ffi.cast('float*', ffi.cast('uint8_t*', at.pitstop + O.pitstop_pos)); ps[0], ps[1], ps[2] = 50, 0, 500
  -- the fake memory answers only inside the heap and the PE header, like ReadProcessMemory would: anything else FAILS (nil / false), it does not crash
  local function inside(a, n) return (a >= H and a + n <= H + 32768 * 8) or (a >= base and a + n <= base + 0x400) end
  local function read(a, n) if not inside(a, n) then return nil end; local b = ffi.new('uint8_t[?]', n); ffi.copy(b, ffi.cast('uint8_t*', a), n); return b end
  local function write(a, src, n) if not inside(a, n) then return false end; ffi.copy(ffi.cast('uint8_t*', a), src, n); return true end
  local env = { keep = { heap, pe }, base = base, read = read, write = write, regions = function() local done; return function() if not done then done = true; return H, 32768 * 8 end end end }
  return env, at, av, function(a) local f = ffi.cast('float*', ffi.cast('uint8_t*', a)); return { f[12], f[13], f[14] } end
end

local function eq(a, b, msg) assert(a[1] == b[1] and a[2] == b[2] and a[3] == b[3], msg .. ': ' .. table.concat(a, ',') .. ' vs ' .. table.concat(b, ',')) end

-- 1. taking the box of slot 2: the avatar, the physics car and the PitStop all hold slot 2's position; the other cars are untouched
local env, at, av, pos = fresh(); P.forget()
assert(P.take(env, 2))
eq(pos(av[1] + O.avatar_pit), { 20, 0, 200 }, 'avatar')
eq(pos(at.car + O.car_pit), { 20, 0, 200 }, 'physics car')
local ps = ffi.cast('float*', ffi.cast('uint8_t*', at.pitstop + O.pitstop_pos)); eq({ ps[0], ps[1], ps[2] }, { 20, 0, 200 }, 'pitstop')
eq(pos(av[2] + O.avatar_pit), { 20, 0, 200 }, 'slot 2 car keeps its own box'); eq(pos(av[3] + O.avatar_pit), { 70, 0, 700 }, 'slot 7 car untouched')

-- 2. then slot 7, then my own slot back (the original, not what was written), then restore
assert(P.take(env, 7)); eq(pos(av[1] + O.avatar_pit), { 70, 0, 700 }, 'slot 7')
assert(P.take(env, 5)); eq(pos(av[1] + O.avatar_pit), { 50, 0, 500 }, 'my own slot again = my original box')
assert(P.take(env, 2)); assert(P.restore(env)); eq(pos(av[1] + O.avatar_pit), { 50, 0, 500 }, 'restore')
local okv, whyv = P.verify(env, 2); assert(okv == false and whyv == 'nothing taken', 'verify after restore: nothing is written any more')

-- 2b. circuit breaker: verify is true while the box is what we wrote, false the moment something else (CSP) rewrites it; it never writes
env, at, av, pos = fresh(); P.forget()
assert(P.take(env, 2)); assert(P.verify(env, 2) == true)
ffi.cast('float*', ffi.cast('uint8_t*', av[1] + O.avatar_pit))[12] = 999   -- somebody else moves it
local good, why2 = P.verify(env, 2); assert(good == false and why2 == 'changed', tostring(why2))
eq(pos(av[1] + O.avatar_pit), { 999, 0, 200 }, 'verify must not write')

-- 2c. a box that is not a rotation (a freed object read by mistake) is refused and nothing is written
env, at, av, pos = fresh(); P.forget()
ffi.cast('float*', ffi.cast('uint8_t*', av[2] + O.avatar_pit))[0] = 7   -- the X axis of slot 2's box is no unit vector
local bad, whybad = P.take(env, 2); assert(bad == nil and whybad == 'box invalid', tostring(whybad))
eq(pos(av[1] + O.avatar_pit), { 50, 0, 500 }, 'nothing written for a garbage box')

-- 3. refusals write nothing: unknown slot, another build, two Sims, a pointer on the wrong class
local before = pos(av[1] + O.avatar_pit)
local ok, why = P.take(env, 9); assert(not ok and why:find('no car holds slot 9'), why)
env, at, av, pos = fresh(); P.forget()
ffi.cast('uint32_t*', ffi.cast('uint8_t*', env.base + 0x80 + 8))[0] = 123
ok, why = P.take(env, 2); assert(not ok and why == 'build', tostring(why)); eq(pos(av[1] + O.avatar_pit), { 50, 0, 500 }, 'build refused: untouched')
env, at, av, pos = fresh(); P.forget()
ffi.cast('uint64_t*', ffi.cast('uint8_t*', at.client + 0x100))[0] = env.base + R.sim   -- a second «Sim»
ok, why = P.take(env, 2); assert(not ok and why == 'sim several', tostring(why))
env, at, av, pos = fresh(); P.forget()
ffi.cast('uint64_t*', ffi.cast('uint8_t*', av[2]))[0] = 0   -- one car in the list that is not a CarAvatar
ok, why = P.take(env, 2); assert(not ok and why:find('car avatar'), tostring(why)); eq(pos(av[1] + O.avatar_pit), { 50, 0, 500 }, 'bad list: untouched')
-- 3b. the Sim is scanned for ONCE: verify (called every frame in the app) must not walk the heap again
env, at, av, pos = fresh(); P.forget()
local scans, inner = 0, env.regions
env.regions = function() scans = scans + 1; return inner() end
assert(P.take(env, 2)); for _ = 1, 50 do assert(P.verify(env, 2)) end
assert(scans == 1, 'the heap was scanned ' .. scans .. ' times')

-- 3c. a write refused half way puts the first places back
env, at, av, pos = fresh(); P.forget()
local real_write, n = env.write, 0
env.write = function(a, s, len) n = n + 1; if n == 2 then return false end; return real_write(a, s, len) end   -- the 2nd of the 3 writes fails
ok, why = P.take(env, 2); assert(not ok and why == 'write', tostring(why))
eq(pos(av[1] + O.avatar_pit), { 50, 0, 500 }, 'half write undone')

-- 4. a garbage pointer (a car list entry in unmapped memory) is a refusal, never a fault
env, at, av, pos = fresh(); P.forget()
ffi.cast('uint64_t*', ffi.cast('uint8_t*', at.sim + O.sim_cars))[0] = 0x7ffdeadbeef0   -- the vector starts in unmapped memory
ok, why = P.take(env, 2); assert(not ok and why == 'cars vector' or why:find('car avatar'), tostring(why))
-- 5. the kill-switch: disabled means nothing is touched, not even read
env, at, av, pos = fresh(); P.forget()
local touched = 0
local plain_read, plain_write = env.read, env.write
env.read = function(...) touched = touched + 1; return plain_read(...) end
env.write = function(...) touched = touched + 1; return plain_write(...) end
P.disabled = true
ok, why = P.take(env, 2); assert(not ok and why == 'disabled' and touched == 0, tostring(why) .. ' touched ' .. touched)
P.disabled = false
ok = P.take(env, 2); assert(ok and touched > 0, 'enabled again: it works')
print('pitbox ok')
