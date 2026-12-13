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
    size_t VirtualQuery(const void*, HLH_MBI*, size_t);
  ]])
  local env = { base = tonumber(ffi.cast('uintptr_t', ffi.C.GetModuleHandleA(nil))) }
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

local function p(a) return ffi.cast('uint8_t*', a) end
local function rd(a, n)
  if n == 1 then return tonumber(p(a)[0]) end
  return tonumber(ffi.cast('uint64_t*', p(a))[0])
end
local function plausible(a) return a and a > 0x10000 and a < 0x7fffffffffff and a % 8 == 0 end

-- The one object whose first qword is `vtable`, or nil when there are none or several.
local function find_unique(env, vtable)
  local found
  for start, size in env.regions() do
    local q = ffi.cast('uint64_t*', p(start))
    for i = 0, math.floor(size / 8) - 1 do
      if tonumber(q[i]) == vtable then
        if found then return nil, 'several' end
        found = start + i * 8
      end
    end
  end
  return found, found and nil or 'none'
end

local function is(a, vtable) return plausible(a) and rd(a) == vtable end

-- Looks everything up and checks it: returns a table with the addresses, or nil and the reason.
function M.locate(env)
  local b = env.base
  local lf = rd(b + 0x3c, 1) + rd(b + 0x3d, 1) * 256   -- e_lfanew (two bytes are enough)
  local stamp = tonumber(ffi.cast('uint32_t*', p(b + lf + 8))[0])
  local size = tonumber(ffi.cast('uint32_t*', p(b + lf + 24 + 56))[0])
  if stamp ~= M.BUILD.stamp or size ~= M.BUILD.size then return nil, 'build' end
  local V = {}
  for k, rva in pairs(M.RVA) do V[k] = b + rva end
  local sim, why = find_unique(env, V.sim)
  if not sim then return nil, 'sim ' .. why end
  local client, pitstop = rd(sim + M.OFF.sim_client), rd(sim + M.OFF.sim_pitstop)
  if not is(client, V.client) or not is(pitstop, V.pit_stop) then return nil, 'sim pointers' end
  local first, last = rd(sim + M.OFF.sim_cars), rd(sim + M.OFF.sim_cars + 8)
  local n = (last - first) / 8
  if not plausible(first) or n < 1 or n > 64 or n ~= math.floor(n) then return nil, 'cars vector' end
  local cars = {}
  for i = 0, n - 1 do
    local a = rd(first + i * 8)
    if not is(a, V.car_avatar) then return nil, 'car avatar ' .. i end
    cars[#cars + 1] = a
  end
  local me = cars[1]   -- Sim::getCar(0) is the local car
  local phys = rd(me + M.OFF.avatar_physics)
  if not is(phys, V.car) then return nil, 'local car' end
  local by_slot = { [rd(client + M.OFF.client_session_id, 1)] = me }
  for i = 2, #cars do
    local net = rd(cars[i] + M.OFF.avatar_net)
    if plausible(net) then by_slot[rd(net + M.OFF.net_session_id, 1)] = cars[i] end
  end
  return { me = me, phys = phys, pitstop = pitstop, by_slot = by_slot, my_slot = rd(client + M.OFF.client_session_id, 1) }
end

local original   -- this car's own box, kept the first time so `restore` can put it back

-- Takes the box of `slot`. Returns true, or nil and the reason (nothing was written then).
function M.take(env, slot)
  local L, why = M.locate(env)
  if not L then return nil, why end
  local src = L.by_slot[slot]
  if not src then return nil, 'no car holds slot ' .. tostring(slot) end
  if not original then original = ffi.new('uint8_t[?]', MAT); ffi.copy(original, p(L.me + M.OFF.avatar_pit), MAT) end
  -- the box to take: the ORIGINAL matrix of that car (read before anyone patched it); for the local slot it is ours
  local m = (src == L.me) and original or p(src + M.OFF.avatar_pit)
  ffi.copy(p(L.me + M.OFF.avatar_pit), m, MAT)
  ffi.copy(p(L.phys + M.OFF.car_pit), m, MAT)
  ffi.copy(p(L.pitstop + M.OFF.pitstop_pos), m + VEC_FROM, 12)
  return true
end

-- Circuit breaker: after taking a box, is the matrix still the one written? true = yes; false = something else (CSP, a reload) wrote the field: the caller must stop writing and must NOT restore over it.
function M.verify(env, slot)
  local L = M.locate(env)
  if not L then return false, 'locate' end
  local src = L.by_slot[slot]
  if not src then return false, 'no car holds slot ' .. tostring(slot) end
  local want = (src == L.me) and original or p(src + M.OFF.avatar_pit)
  if not want then return false, 'nothing taken' end
  for _, a in ipairs({ L.me + M.OFF.avatar_pit, L.phys + M.OFF.car_pit }) do
    if ffi.C.memcmp(p(a), want, MAT) ~= 0 then return false, 'changed' end
  end
  return true
end

function M.restore(env)
  if not original then return nil, 'nothing taken' end
  local L, why = M.locate(env)
  if not L then return nil, why end
  ffi.copy(p(L.me + M.OFF.avatar_pit), original, MAT)
  ffi.copy(p(L.phys + M.OFF.car_pit), original, MAT)
  ffi.copy(p(L.pitstop + M.OFF.pitstop_pos), original + VEC_FROM, 12)
  return true
end

function M.forget() original = nil end   -- for tests: a new session of the game starts without a saved box

return M
