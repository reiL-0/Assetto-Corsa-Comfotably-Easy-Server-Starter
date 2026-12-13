-- Moves THIS car's pit box to the one of another slot (the pit box patch of HLH Banners; design in docs/pit-box-patch.md).
--
-- AC fixes a car's box when it connects (AC_PIT_<sessionID>) and copies it into the car, the PitStop and the pit area checks. Every client already holds the box matrix of every car it knows,
-- so «give me the box of slot K» is a copy of that car's matrix over mine: no coordinates are ever sent, only the slot number. Offsets and vtables come from acs.exe (MD5 55ec9cc3...) with its PDB
-- (ops in docs/pit-box-patch.md); the patch refuses anything else: another build, a Sim not found exactly once, a pointer that does not land on the class it should.
-- Pure LuaJIT FFI; the environment (`env`) is injected so tests/test_pitbox.lua can run it on a fake memory.
local ffi = require('ffi')

pcall(ffi.cdef, 'int memcmp(const void*, const void*, size_t);')

local M = {}

M.BUILD = { stamp = 0x5a55e7a8, size = 0x15e1000 }   -- PE TimeDateStamp and SizeOfImage of the acs.exe the offsets are for
M.RVA = { sim = 0x4d8010, car_avatar = 0x4be5e8, car = 0x4f6eb0, pit_stop = 0x4b7950, client = 0x4a90b8 }   -- vtables: image base 0x140000000 removed
M.OFF = {
  sim_client = 0x1c8, sim_pitstop = 0x1d0, sim_cars = 0x208,           -- Sim: ACClient*, PitStop*, vector<CarAvatar*> (begin, end)
  client_session_id = 0x440,                                           -- ACClient: this client's sessionID (uchar)
  avatar_net = 0x1008, avatar_pit = 0x1078, avatar_physics = 0x1168,   -- CarAvatar: NetCarStateProvider* (null for the local car), pitPosition mat44f, Car*
  net_session_id = 0x78,                                               -- NetCarStateProvider: sessionID (uchar)
  car_pit = 0x3a90,                                                    -- Car: pitPosition mat44f
  pitstop_pos = 0xe0,                                                  -- PitStop: pitPosition vec3f (= M41..M43 of the matrix: bytes 48..59)
}
local MAT, VEC_FROM = 64, 48

-- The real environment: the process' own memory.
function M.real_env()
  pcall(ffi.cdef, [[
    typedef struct { void* base; void* alloc; uint32_t prot; uint64_t size; uint32_t state; uint32_t protect; uint32_t type; } HLH_MBI;
    void* GetModuleHandleA(const char*);
    void* GetCurrentProcess(void);
    size_t VirtualQuery(const void*, HLH_MBI*, size_t);
    int ReadProcessMemory(void*, const void*, void*, size_t, size_t*);
    int WriteProcessMemory(void*, void*, const void*, size_t, size_t*);
  ]])
  local me = ffi.C.GetCurrentProcess()
  local env = { base = tonumber(ffi.cast('uintptr_t', ffi.C.GetModuleHandleA(nil))) }
  -- Every access to the game's memory goes through these two: a page that was freed meanwhile makes them FAIL instead of raising an access violation, which would close the game.
  function env.read(addr, n)
    local buf = ffi.new('uint8_t[?]', n)
    if ffi.C.ReadProcessMemory(me, ffi.cast('const void*', addr), buf, n, nil) == 0 then return nil end
    return buf
  end
  function env.write(addr, src, n)
    return ffi.C.WriteProcessMemory(me, ffi.cast('void*', addr), src, n, nil) ~= 0
  end
  function env.regions()   -- committed, readable-writable private memory: where objects made with `new` live
    local mbi, addr = ffi.new('HLH_MBI[1]'), 0
    return function()
      while ffi.C.VirtualQuery(ffi.cast('void*', addr), mbi, ffi.sizeof(mbi[0])) ~= 0 do
        local start, size = tonumber(ffi.cast('uintptr_t', mbi[0].base)), tonumber(mbi[0].size)
        addr = start + size
        if mbi[0].state == 0x1000 and mbi[0].type == 0x20000 and mbi[0].protect == 0x04 then return start, size end   -- MEM_COMMIT, MEM_PRIVATE, PAGE_READWRITE
      end
      return nil
    end
  end
  return env
end

local function rd(env, a, n)   -- a number (1 byte, 4 or 8 bytes) at `a`, or nil when it cannot be read
  if not (a and a > 0x10000 and a < 0x7fffffffffff) then return nil end
  local b = env.read(a, n or 8)
  if not b then return nil end
  if n == 1 then return tonumber(b[0]) end
  if n == 4 then return tonumber(ffi.cast('uint32_t*', b)[0]) end
  return tonumber(ffi.cast('uint64_t*', b)[0])
end
local function plausible(a) return a and a > 0x10000 and a < 0x7fffffffffff and a % 8 == 0 end

local KEEP = {}
local SIM_AT   -- where the Sim was found; forgotten when its vtable is no longer there
local CHUNK = 1 << 20   -- scan in 1 MB reads

-- The one object whose first qword is `vtable`, or nil when there are none or several. A region that cannot be read is skipped.
local function find_unique(env, vtable)
  local found
  for start, size in env.regions() do
    for off = 0, size - 1, CHUNK do
      local n = math.min(CHUNK, size - off)
      local buf = env.read(start + off, n)
      if buf then
        KEEP[1] = buf   -- a cast pointer does NOT keep its array alive: without this the GC may free the buffer in the middle of the scan
        local q = ffi.cast('uint64_t*', buf)
        for i = 0, math.floor(n / 8) - 1 do
          if tonumber(q[i]) == vtable then
            if found then KEEP[1] = nil; return nil, 'several' end
            found = start + off + i * 8
          end
        end
        KEEP[1] = nil
      end
    end
  end
  return found, found and nil or 'none'
end

local function is(env, a, vtable) return plausible(a) and rd(env, a) == vtable end

-- Writes `n` bytes from `src` at `addr`; false when the game's memory refused.
local function put(env, addr, src, n) return env.write(addr, src, n) end

-- Looks everything up and checks it: returns a table with the addresses, or nil and the reason.
local function locate(env)
  local b = env.base
  local lo, hi = rd(env, b + 0x3c, 1), rd(env, b + 0x3d, 1)
  if not lo or not hi then return nil, 'build' end
  local lf = lo + hi * 256   -- e_lfanew (two bytes are enough)
  local stamp, size = rd(env, b + lf + 8, 4), rd(env, b + lf + 24 + 56, 4)
  if stamp ~= M.BUILD.stamp or size ~= M.BUILD.size then return nil, 'build' end
  local V = {}
  for k, rva in pairs(M.RVA) do V[k] = b + rva end
  local sim, why = SIM_AT, nil
  if not (sim and rd(env, sim) == V.sim) then   -- the Sim is found by scanning ONCE; afterwards only its vtable is checked (a scan of the whole heap per frame would be far too slow)
    sim, why = find_unique(env, V.sim)
    SIM_AT = sim
  end
  if not sim then return nil, 'sim ' .. why end
  local client, pitstop = rd(env, sim + M.OFF.sim_client), rd(env, sim + M.OFF.sim_pitstop)
  if not is(env, client, V.client) or not is(env, pitstop, V.pit_stop) then return nil, 'sim pointers' end
  local first, last = rd(env, sim + M.OFF.sim_cars), rd(env, sim + M.OFF.sim_cars + 8)
  if not plausible(first) or not last then return nil, 'cars vector' end
  local n = (last - first) / 8
  if n < 1 or n > 64 or n ~= math.floor(n) then return nil, 'cars vector' end
  local cars = {}
  for i = 0, n - 1 do
    local a = rd(env, first + i * 8)
    if not is(env, a, V.car_avatar) then return nil, 'car avatar ' .. i end
    cars[#cars + 1] = a
  end
  local me = cars[1]   -- Sim::getCar(0) is the local car
  local phys = rd(env, me + M.OFF.avatar_physics)
  if not is(env, phys, V.car) then return nil, 'local car' end
  local my_slot = rd(env, client + M.OFF.client_session_id, 1)
  if not my_slot then return nil, 'my slot' end
  local by_slot = { [my_slot] = me }
  for i = 2, #cars do
    local net = rd(env, cars[i] + M.OFF.avatar_net)
    local id = plausible(net) and rd(env, net + M.OFF.net_session_id, 1)
    if id then by_slot[id] = cars[i] end
  end
  return { me = me, phys = phys, pitstop = pitstop, by_slot = by_slot, my_slot = my_slot, key = string.format('%x:%x:%x:%x:%d', sim, client, me, phys, my_slot) }
end

function M.locate(env)
  local L, why = locate(env)
  if not L then SIM_AT = nil end   -- a cached Sim that fails any later check is forgotten: the next call scans again
  return L, why
end

local original, orig_key, expected   -- this car's own box (kept the first time, per session key) · the session it belongs to · the matrix last written (what verify checks)

local function finite_box(m)   -- 16 floats: all finite, last column of rows 1-3 zero and M44 = 1 (an AC mat44f); a freed object read by mistake fails this
  local f = ffi.cast('float*', m)
  for i = 0, 15 do local v = f[i]; if v ~= v or v == math.huge or v == -math.huge or math.abs(v) > 1e7 then return false end end
  if not (f[3] == 0 and f[7] == 0 and f[11] == 0 and f[15] == 1) then return false end
  for r = 0, 2 do   -- the three axes of a pit box are unit vectors (a rotation): a matrix of garbage that happens to have the right last column is refused too
    local n = f[r * 4] ^ 2 + f[r * 4 + 1] ^ 2 + f[r * 4 + 2] ^ 2
    if n < 0.9 or n > 1.1 then return false end
  end
  return true
end

-- The caller must NOT call this while the car is in the pit lane or in a stop (a frame read by the physics thread half way is harmless on track, not in a stop).
-- Takes the box of `slot`. Returns true, or nil and the reason (nothing was written then).
function M.take(env, slot)
  if M.disabled then return nil, 'disabled' end   -- the kill-switch (a setting of the app / a file the player drops): nothing is read or written
  local L, why = M.locate(env)
  if not L then return nil, why end
  local src = L.by_slot[slot]
  if not src then return nil, 'no car holds slot ' .. tostring(slot) end
  if orig_key ~= L.key then original, orig_key, expected = env.read(L.me + M.OFF.avatar_pit, MAT), L.key, nil end   -- another session/car: the saved box is not ours any more
  if not original then return nil, 'read' end
  if not finite_box(original) then original, orig_key = nil, nil; return nil, 'own box invalid' end
  -- the box to take: the ORIGINAL matrix of that car (read before anyone patched it); for the local slot it is ours
  local m = (src == L.me) and original or env.read(src + M.OFF.avatar_pit, MAT)
  if not m then return nil, 'read' end
  if not finite_box(m) then return nil, 'box invalid' end
  local prev = env.read(L.me + M.OFF.avatar_pit, MAT)   -- what is there now, to undo a half-done write
  local pv = env.read(L.pitstop + M.OFF.pitstop_pos, 12)
  if not (put(env, L.me + M.OFF.avatar_pit, m, MAT) and put(env, L.phys + M.OFF.car_pit, m, MAT) and put(env, L.pitstop + M.OFF.pitstop_pos, m + VEC_FROM, 12)) then
    if prev and pv then   -- best effort: put back the three places as they were
      put(env, L.me + M.OFF.avatar_pit, prev, MAT); put(env, L.phys + M.OFF.car_pit, prev, MAT); put(env, L.pitstop + M.OFF.pitstop_pos, pv, 12)
    end
    return nil, 'write'
  end
  expected = ffi.new('uint8_t[?]', MAT); ffi.copy(expected, m, MAT)
  return true
end

-- Circuit breaker: after taking a box, is the matrix still the one written? true = yes; false = something else (CSP, a reload) wrote the field: the caller must stop writing and must NOT restore over it.
function M.verify(env, slot)
  local L = M.locate(env)
  if not L then return false, 'locate' end
  if not expected or orig_key ~= L.key then return false, 'nothing taken' end   -- another session: what was written belongs to the old one
  local places = { { L.me + M.OFF.avatar_pit, MAT, 0 }, { L.phys + M.OFF.car_pit, MAT, 0 }, { L.pitstop + M.OFF.pitstop_pos, 12, VEC_FROM } }
  for _, pl in ipairs(places) do
    local have = env.read(pl[1], pl[2])
    if not have or ffi.C.memcmp(have, expected + pl[3], pl[2]) ~= 0 then return false, 'changed' end
  end
  return true
end

function M.restore(env)
  if not original then return nil, 'nothing taken' end
  local L, why = M.locate(env)
  if not L then return nil, why end
  if orig_key ~= L.key then return nil, 'other session' end   -- never write the box of an old session over a new one
  if not (put(env, L.me + M.OFF.avatar_pit, original, MAT) and put(env, L.phys + M.OFF.car_pit, original, MAT) and put(env, L.pitstop + M.OFF.pitstop_pos, original + VEC_FROM, 12)) then
    return nil, 'write'
  end
  expected = nil   -- the box is ours again: verify() has nothing written to compare with, it must not call the restored matrix «changed»
  return true
end

function M.forget() original, orig_key, expected = nil, nil, nil; SIM_AT = nil end   -- for tests: a new session of the game starts without a saved box

return M
