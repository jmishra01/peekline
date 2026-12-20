-- A Python process that stays open, runs parts of a file and remembers variables
local M = {}

-- Code that was run earlier reports the line numbers it had then. Edits since
-- are kept in a log, so those lines can be found where they are now.

---@class peekline.Log
---@field last_id integer
---@field edits integer[][] {first, last, new_last} per edit, as in nvim_buf_attach
---@field sent_at table<integer, integer> request id to the number of edits before it

---@class peekline.Session: peekline.Log
---@field job vim.SystemObj
---@field busy? integer id of the request being run
---@field reply? fun(reply: table)
---@field interrupted? boolean
---@field stale? boolean the running request's results are no longer wanted
---@field calls table<string, string> the last call typed for each function

---@param command string[]
---@param on_end fun(session: peekline.Session, code: integer)
---@return peekline.Session
function M.start(command, on_end)
  local session = { last_id = 0, edits = {}, sent_at = {}, calls = {} }
  local partial = ""

  local function receive(line)
    local reply = vim.json.decode(line)
    if reply.id ~= session.busy then return end
    reply.stale = session.stale
    session.busy, session.interrupted, session.stale = nil, nil, nil

    reply.results = M.locate_all(session, reply.results)
    -- Older results to replace: those of the code that ran, and of every
    -- function that was called, including the lines this call did not reach
    local replaced = {}
    local function replace(chunk, first, last)
      for number = first, last do
        local now = M.locate(session, chunk, number)
        if now then replaced[now] = true end
      end
    end
    if reply.ran then replace(reply.id, unpack(reply.ran)) end
    for _, fn in ipairs(reply.entered) do replace(unpack(fn)) end
    reply.replaced = replaced
    session.reply(reply)
  end

  session.job = vim.system(command, {
    stdin = true,
    stdout = function(_, data)
      partial = partial .. (data or "")
      local lines = vim.split(partial, "\n", { plain = true })
      partial = table.remove(lines)
      for _, line in ipairs(lines) do
        vim.schedule(function() receive(line) end)
      end
    end,
  }, vim.schedule_wrap(function(out) on_end(session, out.code) end))
  return session
end

---@param session peekline.Session
---@param request table gets its id here
---@param on_reply fun(reply: table)
function M.send(session, request, on_reply)
  session.last_id = session.last_id + 1
  request.id = session.last_id
  session.sent_at[request.id] = #session.edits
  session.busy, session.reply = request.id, on_reply
  session.job:write(vim.json.encode(request) .. "\n")
end

-- Ask the running code to stop. If it was asked before, end the process.
---@return boolean asked false if the session is gone
function M.interrupt(session)
  if session.interrupted then
    session.job:kill("sigkill")
    return false
  end
  session.interrupted = true
  session.job:kill("sigint")
  return true
end

-- Closing stdin lets the script's files and exit handlers finish
function M.close(session)
  session.job:write(nil)
end

function M.forget_results(session)
  if session.busy then session.stale = true end
end

function M.edited(session, first, last, new_last)
  local edits = session.edits
  local previous = edits[#edits]
  -- Typing on one line repeats the same edit
  local repeated = previous and last == new_last and previous[1] == first
    and previous[2] == last and previous[3] == new_last
  local id = session.last_id
  if repeated and (session.sent_at[id] or 0) < #edits then return end
  table.insert(edits, { first, last, new_last })
end

-- Where a line is after one edit, or nil if the edit changed or deleted it
---@return integer?
function M.shift(line, first, last, new_last)
  if line > last then return line + new_last - last end
  if line > first then return nil end
  return line
end

-- Where a line of earlier code is now, or nil if it was changed or deleted
---@return integer?
function M.locate(log, chunk, line)
  for i = (log.sent_at[chunk] or 0) + 1, #log.edits do
    line = M.shift(line, unpack(log.edits[i]))
    if not line then return nil end
  end
  return line
end

-- The results whose lines still exist, with their current line numbers
function M.locate_all(log, results)
  local here = {}
  for _, result in ipairs(results) do
    local line = M.locate(log, result.chunk, result.line)
    if line then table.insert(here, vim.tbl_extend("force", result, { line = line })) end
  end
  return here
end

return M
