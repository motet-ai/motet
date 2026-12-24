"""
Motet - Conversation Inbox Scripts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The Lua scripts that change a conversation's marker, inbox and queue,
    one script a change, so each happens at once or not at all. The inbox
    (``motet.core.conversations.inbox``) runs them; the Valkey gateway lists
    them, since a worker seat may run only the scripts it knows.

Dependencies:
    - none

Usage:
    from motet.core.distributed.inbox_scripts import CLAIM, SCRIPTS

    client.eval(CLAIM, len(keys), *keys, *args)

Notes:
    - This module imports nothing, and must not: the gateway reads it while
      it loads its settings, before it knows how to reach a tenant's Valkey.
      An import that opens a Valkey client then leaves the gateway with one
      that reads the platform's Valkey alone, and it refuses every dispatch
      from a tenant's worker to another of its workers or a bundle's seat.
    - Every script touches only its KEYS, which the gateway checks against
      the seat's rules like any other command's.
"""

from __future__ import annotations

# KEYS (every script): 1 marker, 2 inbox, 3 waiting, 4 queue, 5 held, 6 receipts, 7 suspended, 8 unanswered,
# 9 taken by the caller's loop, 10 taken by the next loop, 11 the tenant's conversations with waiting turns, 12 the
# loop's work record: what it started in the background (sub-agents). Its fields: ``loop`` (the loop that reads it),
# ``parked`` (how to resume a turn that waits for the approval of one of them) and, for each item, ``state:<id>``
# (running, waiting for an approval, done, read), ``about:<id>`` and ``result:<id>``.
_LUA_HELPERS = """
local function claim(loop, task, agent, surface, now, ttl, confirmed)
  redis.call('DEL', KEYS[1])
  redis.call('HSET', KEYS[1], 'loop_id', loop, 'task_id', task, 'state', 'running', 'agent_id', agent,
             'surface_id', surface, 'since', now, 'confirmed', confirmed)
  redis.call('EXPIRE', KEYS[1], ttl)
end
local function message_waits()
  local n = 0
  for _, m in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do
    if string.sub(m, 1, 8) == 'message:' then n = n + 1 end
  end
  return n
end
local function suspended_turns(now)
  local n, all = 0, redis.call('HGETALL', KEYS[7])
  for i = 1, #all, 2 do
    if tonumber(all[i + 1]) <= tonumber(now) then
      redis.call('HDEL', KEYS[7], all[i])
      if message_waits() > 0 then redis.call('SET', KEYS[5], 'approval_expired') end
    else
      n = n + 1
    end
  end
  return n
end
local function forget_wait(member, id)
  redis.call('ZREM', KEYS[3], member)
  redis.call('HDEL', KEYS[4], id)
  if message_waits() == 0 then redis.call('DEL', KEYS[5]) end
end
local function add_wait(member, id, payload, now, conversation, ttl)
  if not redis.call('ZSCORE', KEYS[3], member) then
    -- Whole milliseconds, as the score is kept: a fraction would let two in one millisecond tie.
    local score, last = math.floor(tonumber(now) * 1000), redis.call('ZRANGE', KEYS[3], -1, -1, 'WITHSCORES')
    if last[2] and tonumber(last[2]) >= score then score = tonumber(last[2]) + 1 end
    redis.call('ZADD', KEYS[3], string.format('%.0f', score), member)
  end
  redis.call('HSET', KEYS[4], id, payload)
  redis.call('EXPIRE', KEYS[3], ttl)
  redis.call('EXPIRE', KEYS[4], ttl)
  redis.call('SADD', KEYS[11], conversation)
end
local function receipt(id, task, ttl)
  redis.call('HSET', KEYS[6], id, task)
  redis.call('EXPIRE', KEYS[6], ttl)
end
local function work_states()
  local n, all = {running = 0, waiting = 0, done = 0, read = 0}, redis.call('HGETALL', KEYS[12])
  for i = 1, #all, 2 do
    if string.sub(all[i], 1, 6) == 'state:' then n[all[i + 1]] = n[all[i + 1]] + 1 end
  end
  return n
end
local function work_left()
  local n = work_states()
  return n.running + n.waiting
end
local function mark_read(entries)
  for _, entry in ipairs(entries) do
    local field = 'state:' .. (cjson.decode(entry).item or '')
    if redis.call('HGET', KEYS[12], field) == 'done' then redis.call('HSET', KEYS[12], field, 'read') end
  end
end
local function record_taken(key, read, entries, now, ttl)
  redis.call('HSET', key, read, cjson.encode({at = tonumber(now), entries = entries, work_left = work_left()}))
  redis.call('EXPIRE', key, ttl)
end
local function carried(entries)
  local out = {}
  for _, entry in ipairs(entries) do
    local sender = cjson.decode(entry).sender
    if sender ~= 'runtime' and sender ~= 'parent' then out[#out + 1] = entry end
  end
  return out
end
local function taken_entries(key)
  local reads = redis.call('HKEYS', key)
  table.sort(reads, function(a, b) return (tonumber(a) or -1) < (tonumber(b) or -1) end)
  local out = {}
  for _, read in ipairs(reads) do
    for _, entry in ipairs(cjson.decode(redis.call('HGET', key, read)).entries) do out[#out + 1] = entry end
  end
  return carried(out)
end
"""

# ARGV: mode, now, loop, task, agent, surface, message id, entry, route ttl, ttl, receipt ttl, queue max,
# conversation, queue ttl, from the queue ('1' when the message is sent from it). Mode 'running' writes only to the loop
# named by ARGV[3], while it runs. A 'steered' answer ends with what wakes that loop when it waits on its inbox.
WRITE = _LUA_HELPERS + """
local mode, now, id, entry = ARGV[1], ARGV[2], ARGV[7], ARGV[8]
local queued = 'message:' .. id
if ARGV[15] == '1' and not redis.call('ZSCORE', KEYS[3], queued) then return {'gone'} end
local held = redis.call('HMGET', KEYS[1], 'loop_id', 'task_id', 'state', 'agent_id', 'surface_id', 'wait')
if mode == 'running' and (held[1] ~= ARGV[3] or held[3] ~= 'running') then return {'idle', '', '', 0, ''} end
local function enqueue()
  local waiting = message_waits()
  if waiting >= tonumber(ARGV[12]) then return {'queue_full', held[1] or '', held[2] or '', waiting} end
  add_wait(queued, id, entry, now, ARGV[13], ARGV[14])
  return {'queued', held[1] or '', held[2] or '', waiting + 1}
end
local function sent()
  if ARGV[15] == '1' then
    forget_wait(queued, id)
    redis.call('DEL', KEYS[5])
  end
end
if held[1] then
  if mode == 'queue' then return enqueue() end
  local other_agent = ARGV[5] ~= '' and held[4] ~= '' and held[4] and ARGV[5] ~= held[4]
  local other_surface = ARGV[6] ~= '' and held[5] ~= '' and held[5] and ARGV[6] ~= held[5]
  if mode == 'refuse' or other_agent or other_surface then return {'busy', held[1], held[2], 0} end
  sent()
  redis.call('RPUSH', KEYS[2], entry)
  redis.call('EXPIRE', KEYS[2], ARGV[10])
  if held[3] == 'running' then receipt(id, held[2], ARGV[11]) end
  return {held[3] == 'running' and 'steered' or 'closing', held[1], held[2], 0, held[6] or ''}
end
if mode == 'queue' and (message_waits() > 0 or suspended_turns(now) > 0) then return enqueue() end
sent()
claim(ARGV[3], ARGV[4], ARGV[5], ARGV[6], now, ARGV[9], '0')
if ARGV[15] == '1' then record_taken(KEYS[10], 'start', {entry}, now, ARGV[10]) end
receipt(id, ARGV[4], ARGV[11])
return {'started', ARGV[3], ARGV[4], 0}
"""

# ARGV: now, loop, task, agent, surface, wait payload ('' = do not wait), conversation, ttl, suspension id, the work
# record that lists this loop ('' = none).
CLAIM = _LUA_HELPERS + """
local loop, task = ARGV[2], ARGV[3]
local held = redis.call('HMGET', KEYS[1], 'loop_id', 'task_id')
if held[1] and held[1] ~= loop then
  if held[2] == task then return {'guest', held[1], held[2], {}} end
  if ARGV[6] ~= '' then
    add_wait('turn:' .. loop, loop, ARGV[6], ARGV[1], ARGV[7], ARGV[8])
    return {'waiting', held[1], held[2], {}}
  end
  return {'busy', held[1], held[2], {}}
end
if held[1] then
  redis.call('HSET', KEYS[1], 'confirmed', '1', 'agent_id', ARGV[4], 'surface_id', ARGV[5], 'task_id', task)
  redis.call('HDEL', KEYS[1], 'wait')
  redis.call('EXPIRE', KEYS[1], ARGV[8])
else
  claim(loop, task, ARGV[4], ARGV[5], ARGV[1], ARGV[8], '1')
end
if ARGV[10] ~= '' then redis.call('HSET', KEYS[1], 'listed_in', ARGV[10]) end
forget_wait('turn:' .. loop, loop)
if ARGV[9] ~= '' then redis.call('HDEL', KEYS[7], ARGV[9]) end
local left = redis.call('LRANGE', KEYS[8], 0, -1)
if #left > 0 then
  record_taken(KEYS[9], 'unanswered', left, ARGV[1], ARGV[8])
  redis.call('DEL', KEYS[8])
end
return {'held', loop, task, redis.call('HGETALL', KEYS[9])}
"""

# ARGV: loop, read number, ttl, now.
TAKE = _LUA_HELPERS + """
local before = redis.call('HGET', KEYS[9], ARGV[2])
if before then return before end
if redis.call('HGET', KEYS[1], 'loop_id') ~= ARGV[1] then return '' end
local entries = redis.call('LRANGE', KEYS[2], 0, -1)
if #entries == 0 then return '' end
record_taken(KEYS[9], ARGV[2], entries, ARGV[4], ARGV[3])
mark_read(entries)
redis.call('DEL', KEYS[2])
return redis.call('HGET', KEYS[9], ARGV[2])
"""

# ARGV: loop, read number, ttl, now, mode: 'open' (a message reopens the loop), 'last' (as 'open', for a loop with one
# step left: it goes on once everything it started is done), 'leave' (what is in the inbox starts the next turn) or
# 'drain' (the turn stores it unanswered); then what wakes the loop ('' = it asks again itself), conversation.
# An open loop that started work does not close while some is out: 'working' (it waits for the next entry), or
# 'approval' when all that is out waits for one.
CLOSE = _LUA_HELPERS + """
local open = ARGV[5] == 'open' or ARGV[5] == 'last'
local before = redis.call('HGET', KEYS[9], ARGV[2])
if before then return {open and 'reopened' or 'closing', before} end
local held = redis.call('HMGET', KEYS[1], 'loop_id', 'state')
if held[1] ~= ARGV[1] then return {'lost', ''} end
local entries = {}
if ARGV[5] == 'drain' or (open and held[2] ~= 'closing') then
  entries = redis.call('LRANGE', KEYS[2], 0, -1)
  if ARGV[5] == 'drain' then entries = carried(entries) end
end
if open and held[2] ~= 'closing' then
  if work_left() > 0 and (#entries == 0 or ARGV[5] == 'last') then
    if work_states().running == 0 then return {'approval', ''} end
    if ARGV[6] ~= '' then
      redis.call('HSET', KEYS[1], 'wait', ARGV[6])
      redis.call('SADD', KEYS[11], ARGV[7])
    end
    return {'working', ''}
  end
end
if #entries > 0 then
  record_taken(KEYS[9], ARGV[2], entries, ARGV[4], ARGV[3])
  mark_read(entries)
  redis.call('DEL', KEYS[2])
end
local found = redis.call('HGET', KEYS[9], ARGV[2]) or ''
if open and #entries > 0 then return {'reopened', found} end
redis.call('HSET', KEYS[1], 'state', 'closing')
return {'closing', found}
"""

# ARGV: now, loop ('' = only a free conversation, for the sweep), keep what the loop took as unanswered ('1'),
# reason the queue is held ('' = the turn ended with a reply), suspension id, its expiry, next loop, next task, ttl,
# receipt ttl, conversation. The answer ends with how much of the loop's own work was still out: a turn that ends drops
# its record, one that is suspended keeps it.
RELEASE = _LUA_HELPERS + """
local now, loop, task, ttl = ARGV[1], ARGV[7], ARGV[8], ARGV[9]
local holder, left = redis.call('HGET', KEYS[1], 'loop_id'), 0
if ARGV[2] == '' then
  if holder then return {'busy', '', '', '', 0} end
elseif holder ~= ARGV[2] then
  return {'lost', '', '', '', 0}
end
if ARGV[2] ~= '' then
  if ARGV[3] == '1' then
    for _, entry in ipairs(taken_entries(KEYS[9])) do redis.call('RPUSH', KEYS[8], entry) end
    redis.call('EXPIRE', KEYS[8], ttl)
  end
  redis.call('DEL', KEYS[9])
  left = work_left()
  if ARGV[5] == '' then redis.call('DEL', KEYS[12]) end
end
if ARGV[5] ~= '' then
  redis.call('HSET', KEYS[7], ARGV[5], ARGV[6])
  redis.call('EXPIRE', KEYS[7], ttl)
end
if ARGV[4] ~= '' and message_waits() > 0 then redis.call('SET', KEYS[5], ARGV[4]) end
local function start(entry)
  local outer = cjson.decode(entry)
  claim(loop, task, outer.agent_id or '', '', now, ttl, '1')
  record_taken(KEYS[10], 'start', {entry}, now, ttl)
  receipt(outer.message_id, task, ARGV[10])
  return {'message', loop, task, entry, left}
end
local arrived = carried(redis.call('LRANGE', KEYS[2], 0, -1))
redis.call('DEL', KEYS[2])
if arrived[1] then
  for i = 2, #arrived do
    redis.call('RPUSH', KEYS[2], arrived[i])
    receipt(cjson.decode(arrived[i]).message_id, task, ARGV[10])
  end
  if arrived[2] then redis.call('EXPIRE', KEYS[2], ttl) end
  return start(arrived[1])
end
local blocked = suspended_turns(now) > 0 or redis.call('EXISTS', KEYS[5]) == 1
for _, member in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do
  local kind, id = string.match(member, '^(%a+):(.*)$')
  if kind == 'turn' or not blocked then
    local payload = redis.call('HGET', KEYS[4], id)
    redis.call('ZREM', KEYS[3], member)
    redis.call('HDEL', KEYS[4], id)
    if payload and kind == 'message' then return start(payload) end
    if payload then
      local turn = cjson.decode(payload)
      claim(turn.loop_id, turn.task_id, turn.agent_id or '', '', now, ttl, '1')
      return {'turn', turn.loop_id, turn.task_id, payload, left}
    end
  end
end
if redis.call('ZCARD', KEYS[3]) == 0 then redis.call('SREM', KEYS[11], ARGV[11]) end
if ARGV[2] ~= '' then redis.call('DEL', KEYS[1]) end
return {'free', '', '', '', left}
"""

# ARGV: the stale loop, ttl.
TAKEOVER = _LUA_HELPERS + """
if redis.call('HGET', KEYS[1], 'loop_id') ~= ARGV[1] then return 0 end
local left = taken_entries(KEYS[9])
for _, entry in ipairs(carried(redis.call('LRANGE', KEYS[2], 0, -1))) do left[#left + 1] = entry end
for _, entry in ipairs(left) do redis.call('RPUSH', KEYS[8], entry) end
if #left > 0 then redis.call('EXPIRE', KEYS[8], ARGV[2]) end
if message_waits() > 0 then redis.call('SET', KEYS[5], 'failed') end
redis.call('DEL', KEYS[1], KEYS[2], KEYS[9], KEYS[12])
return 1
"""

# ARGV: loop, why ('refused' or 'failed'), now, conversation, queue ttl. The messages of a turn that could not be
# started go to the front of the queue, which is held; returns their ids.
GIVE_BACK = _LUA_HELPERS + """
if redis.call('HGET', KEYS[1], 'loop_id') ~= ARGV[1] then return {} end
local back = taken_entries(KEYS[9])
for _, entry in ipairs(carried(redis.call('LRANGE', KEYS[2], 0, -1))) do back[#back + 1] = entry end
local first, ids = redis.call('ZRANGE', KEYS[3], 0, 0, 'WITHSCORES'), {}
local score = first[2] and tonumber(first[2]) or math.floor(tonumber(ARGV[3]) * 1000)
for i, entry in ipairs(back) do
  local id = cjson.decode(entry).message_id
  redis.call('ZADD', KEYS[3], string.format('%.0f', score - #back + i - 1), 'message:' .. id)
  redis.call('HSET', KEYS[4], id, entry)
  redis.call('HDEL', KEYS[6], id)
  ids[i] = id
end
if #back > 0 then
  redis.call('EXPIRE', KEYS[3], ARGV[5])
  redis.call('EXPIRE', KEYS[4], ARGV[5])
  redis.call('SADD', KEYS[11], ARGV[4])
  redis.call('SET', KEYS[5], ARGV[2])
end
redis.call('DEL', KEYS[1], KEYS[2], KEYS[9])
return ids
"""

# ARGV: message id, new entry ('' = take it off the queue). Returns the entry it had, or false once it started.
QUEUE_EDIT = _LUA_HELPERS + """
local member = 'message:' .. ARGV[1]
if not redis.call('ZSCORE', KEYS[3], member) then return false end
local before = redis.call('HGET', KEYS[4], ARGV[1])
if ARGV[2] == '' then
  forget_wait(member, ARGV[1])
else
  redis.call('HSET', KEYS[4], ARGV[1], ARGV[2])
end
return before
"""


_LUA_WORK = _LUA_HELPERS + """
local function post(entry, ttl)
  redis.call('RPUSH', KEYS[2], entry)
  redis.call('EXPIRE', KEYS[2], ttl)
end
"""

# ARGV: loop, work id, ttl, limit, kind, then each item and what is known about it. Only the loop that holds the
# conversation starts work. ``limit`` counts what is out of one kind. A single item whose ``same`` is that of one still
# out starts nothing. An item whose result was read may be started again; one whose result is still to be read may not.
# Returns {'ok' | 'lost' | 'full' | 'same' | 'unread', the item that is out already or unread}.
WORK_OPEN = _LUA_WORK + """
local held = redis.call('HMGET', KEYS[1], 'loop_id', 'state')
if held[1] ~= ARGV[1] or held[2] ~= 'running' then return {'lost', ''} end
local row, out = {}, 0
local all = redis.call('HGETALL', KEYS[12])
for i = 1, #all, 2 do row[all[i]] = all[i + 1] end
for i = 6, #ARGV, 2 do
  local was = row['state:' .. ARGV[i]]
  if was == 'done' then return {'unread', ARGV[i]} end
  if not was or was == 'read' then out = out + 1 end
end
local wanted = cjson.decode(ARGV[7]).same
for name, value in pairs(row) do
  if string.sub(name, 1, 6) == 'state:' and (value == 'running' or value == 'waiting') then
    local item = string.sub(name, 7)
    local about = cjson.decode(row['about:' .. item])
    if about.kind == ARGV[5] then
      if wanted and about.same == wanted then return {'same', item} end
      out = out + 1
    end
  end
end
if out > tonumber(ARGV[4]) then return {'full', ''} end
redis.call('HSET', KEYS[1], 'work', ARGV[2])
redis.call('HSET', KEYS[12], 'loop', ARGV[1])
for i = 6, #ARGV, 2 do
  local was = row['state:' .. ARGV[i]]
  if not was or was == 'read' then
    redis.call('HDEL', KEYS[12], 'result:' .. ARGV[i])
    redis.call('HSET', KEYS[12], 'state:' .. ARGV[i], 'running', 'about:' .. ARGV[i], ARGV[i + 1])
  end
end
redis.call('EXPIRE', KEYS[12], ARGV[3])
return {'ok', ''}
"""

# ARGV: item, its new state ('running', 'waiting' or 'done'; 'sent' only fills in what is known of one that has not
# begun), its result as an inbox entry (done) or what else is known about it now, ttl. A result is kept in the record, and
# goes to the inbox only while the loop that reads the record holds the conversation. Returns {'gone' | 'kept' | 'posted' | 'resume', what wakes the loop or resumes its turn}.
WORK_POST = _LUA_WORK + """
local item, state = ARGV[1], ARGV[2]
local was = redis.call('HGET', KEYS[12], 'state:' .. item)
if not was or was == 'done' or was == 'read' then return {'gone', ''} end
if state == 'done' then
  redis.call('HSET', KEYS[12], 'result:' .. item, ARGV[3])
else
  local about = cjson.decode(redis.call('HGET', KEYS[12], 'about:' .. item))
  if state == 'sent' and about.command_id then return {'kept', ''} end
  for name, value in pairs(cjson.decode(ARGV[3])) do about[name] = value end
  redis.call('HSET', KEYS[12], 'about:' .. item, cjson.encode(about))
  if state == 'sent' then return {'kept', ''} end
end
redis.call('HSET', KEYS[12], 'state:' .. item, state)
local record = redis.call('HMGET', KEYS[12], 'loop', 'parked')
if state == 'done' and record[2] then
  redis.call('HDEL', KEYS[12], 'parked')
  return {'resume', record[2]}
end
local held = redis.call('HMGET', KEYS[1], 'loop_id', 'wait')
if held[1] ~= record[1] then return {'kept', ''} end
if state == 'done' then post(ARGV[3], ARGV[4]) end
if state == 'running' or (state == 'waiting' and work_states().running > 0) then return {'posted', ''} end
return {'posted', held[2] or ''}
"""

# ARGV: loop, work id, ttl. A resumed turn's loop goes on with the work: it reads what was kept meanwhile.
WORK_ADOPT = _LUA_WORK + """
if redis.call('HGET', KEYS[1], 'loop_id') ~= ARGV[1] then return 0 end
local reader = redis.call('HGET', KEYS[12], 'loop')
if not reader or reader == ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 'work', ARGV[2])
redis.call('HSET', KEYS[12], 'loop', ARGV[1])
redis.call('HDEL', KEYS[12], 'parked')
local found, all = 0, redis.call('HGETALL', KEYS[12])
for i = 1, #all, 2 do
  if string.sub(all[i], 1, 6) == 'state:' and all[i + 1] == 'done' then
    post(redis.call('HGET', KEYS[12], 'result:' .. string.sub(all[i], 7)), ARGV[3])
    found = found + 1
  end
end
return found
"""

# ARGV: how to resume the turn. It waits for an approval of something it started: 1 when a result is there already (the
# caller resumes the turn), else 0 and the next result does.
WORK_PARK = _LUA_WORK + """
if redis.call('EXISTS', KEYS[12]) == 0 or work_states().done > 0 then return 1 end
redis.call('HSET', KEYS[12], 'parked', ARGV[1])
return 0
"""


#: Every script here: the Valkey gateway lets a seat run these and no others of its own.
SCRIPTS = (WRITE, CLAIM, TAKE, CLOSE, RELEASE, TAKEOVER, GIVE_BACK, QUEUE_EDIT,
           WORK_OPEN, WORK_POST, WORK_ADOPT, WORK_PARK)

__all__ = ["CLAIM", "CLOSE", "GIVE_BACK", "QUEUE_EDIT", "RELEASE", "SCRIPTS", "TAKE", "TAKEOVER", "WORK_ADOPT",
           "WORK_OPEN", "WORK_PARK", "WORK_POST", "WRITE"]
