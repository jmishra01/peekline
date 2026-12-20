-- Run the current Python buffer and show each line's result below it as virtual text
local session = require("peekline.session")

local M = {}

local TIMEOUT = 10 -- seconds

---@type "below"|"eol" below the line, or at the end of it
local position = "below"

local ns = vim.api.nvim_create_namespace("peekline")
local group = vim.api.nvim_create_augroup("peekline", { clear = true })

---@class peekline.State
---@field job? vim.SystemObj
---@field log? peekline.Log edits made since the job started
---@field redraw? boolean a redraw is scheduled
---@field auto? boolean run on save
---@field results? table[] what is on screen, kept to redraw it in the other position
---@field session? peekline.Session the process that runs parts of the file

---@type table<integer, peekline.State>
local states = {}

local function notify(msg, level)
  vim.notify(msg, level or vim.log.levels.INFO, { title = "peekline" })
end

local function clear_marks(buf)
  vim.api.nvim_buf_clear_namespace(buf, ns, 0, -1)
end

local function get_state(buf)
  if states[buf] then return states[buf] end
  local state = {}
  states[buf] = state

  -- Results stay while you edit: they move with their line, and only those on
  -- a line that was itself changed go away
  local function changed(first, last, new_last)
    if state.session then session.edited(state.session, first, last, new_last) end
    if state.log then session.edited(state.log, first, last, new_last) end
    if not state.results then return end

    local kept = {}
    for _, result in ipairs(state.results) do
      result.line = session.shift(result.line, first, last, new_last)
      if result.line then table.insert(kept, result) end
    end
    local same = #kept == #state.results and last == new_last
    state.results = kept
    if same or state.redraw then return end
    state.redraw = true
    vim.schedule(function()
      state.redraw = nil
      if states[buf] == state and vim.api.nvim_buf_is_loaded(buf) then
        M.redraw(buf)
      end
    end)
  end
  local function attach()
    vim.api.nvim_buf_attach(buf, false, {
      on_lines = function(_, _, _, first, last, new_last) changed(first, last, new_last) end,
      on_reload = function() changed(0, math.huge, 0) end,
      on_detach = vim.schedule_wrap(function()
        -- `:edit` detaches too, but the buffer lives on
        if vim.api.nvim_buf_is_loaded(buf) then
          changed(0, math.huge, 0)
          return attach()
        end
        if state.job then state.job:kill("sigkill") end
        if state.session then session.close(state.session) end
        state.session, states[buf] = nil, nil
      end),
    })
  end
  attach()
  return state
end

-- The nearest .venv above the file, else whatever python3 is on PATH
local function find_python(path)
  local start = path ~= "" and vim.fs.dirname(path) or vim.fn.getcwd()
  local venv = vim.fs.find(".venv", { path = start, upward = true, type = "directory" })[1]
  local python = venv and venv .. "/bin/python"
  return python and vim.fn.executable(python) == 1 and python or "python3"
end

local function truncate(text, width)
  if vim.fn.strdisplaywidth(text) <= width then return text end
  local chars = vim.fn.strchars(text)
  while chars > 0 and vim.fn.strdisplaywidth(text) > width - 1 do
    chars = chars - 1
    text = vim.fn.strcharpart(text, 0, chars)
  end
  return text .. "…"
end

-- Virtual text for the end of the line, or nil if the results don't fit there
local function eol_text(buf, win, line, items, width)
  local code = vim.api.nvim_buf_get_lines(buf, line - 1, line, false)[1]
  local used = vim.api.nvim_buf_call(buf, function() return vim.fn.strdisplaywidth(code) end)
  if win ~= -1 and vim.wo[win].wrap then
    used = used % width -- only the last row of a wrapped line counts
  end
  local room = width - used - 2
  if room < 10 then return nil end

  if #items == 1 then
    return { { " " }, { truncate(items[1].text, room), items[1].hl } }
  end
  local chunks = {}
  for i, item in ipairs(items) do
    local gap = i == 1 and " " or "  "
    room = room - vim.fn.strdisplaywidth(item.text) - (i == 1 and 0 or 2)
    vim.list_extend(chunks, { { gap }, { item.text, item.hl } })
  end
  return room >= 0 and chunks or nil
end

local function render(buf, results)
  clear_marks(buf)
  local win = vim.fn.bufwinid(buf)
  local width = 80
  if win ~= -1 then
    width = vim.api.nvim_win_get_width(win) - vim.fn.getwininfo(win)[1].textoff
  end

  local last = vim.api.nvim_buf_line_count(buf)
  local by_line = {}
  for _, result in ipairs(results) do
    local line = math.max(1, math.min(result.line, last))
    by_line[line] = by_line[line] or {}
    table.insert(by_line[line], {
      text = result.text:gsub("%c", " "),
      hl = result.error and "PeeklineError" or "PeeklineResult",
    })
  end

  for line, items in pairs(by_line) do
    local mark = {}
    local virt_text = position == "eol" and eol_text(buf, win, line, items, width)
    if virt_text then
      mark.virt_text, mark.virt_text_pos = virt_text, "eol"
    else
      local indent = vim.api.nvim_buf_call(buf, function() return vim.fn.indent(line) end)
      mark.virt_lines = vim.tbl_map(function(item)
        return { { (" "):rep(indent) }, { truncate(item.text, math.max(width - indent, 10)), item.hl } }
      end, items)
    end
    vim.api.nvim_buf_set_extmark(buf, ns, line - 1, 0, mark)
  end
end

function M.redraw(buf)
  local state = states[buf]
  if state and state.results then render(buf, state.results) else clear_marks(buf) end
end

local function stop_job(state)
  if state.job then
    state.job:kill("sigkill")
    state.job = nil
  end
end

-- Clear the results. While part of the file is running, stop that instead.
function M.clear(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  local state = get_state(buf)
  if state.session and state.session.busy then
    if session.interrupt(state.session) then return notify("Stopping…") end
    state.session = nil
    return notify("Did not stop, so the session was ended", vim.log.levels.WARN)
  end
  stop_job(state)
  state.results = nil
  clear_marks(buf)
end

local function report(results)
  local final = results[#results]
  if not final then
    notify("Finished, nothing to show")
  elseif final.error then
    notify("Stopped at line " .. final.line, vim.log.levels.WARN)
  end
end

local function current_source(buf)
  return table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n") .. "\n"
end

local function runner_command(path, mode)
  local runner = vim.api.nvim_get_runtime_file("lua/peekline/runner.py", false)[1]
  return { find_python(path), runner, path, mode }
end

-- Run the whole file in a process of its own
function M.run(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  if vim.bo[buf].filetype ~= "python" then
    return notify("Not a Python file", vim.log.levels.WARN)
  end
  local state = get_state(buf)
  stop_job(state)
  state.results = nil
  clear_marks(buf)
  if state.session then session.forget_results(state.session) end
  local log = { last_id = 0, edits = {}, sent_at = {} }
  local path = vim.api.nvim_buf_get_name(buf)

  local job
  local ok, err = pcall(function()
    job = vim.system(runner_command(path, tostring(TIMEOUT)), {
      stdin = current_source(buf),
      -- The runner stops itself; this is for when it is too stuck to do so
      timeout = (TIMEOUT + 2) * 1000,
    }, vim.schedule_wrap(function(out)
      -- Cleared, or started again, since
      if state.job ~= job then return end
      state.job, state.log = nil, nil
      if not vim.api.nvim_buf_is_loaded(buf) then return end

      local decoded, results = pcall(vim.json.decode, out.stdout or "")
      if not decoded then
        local reason = out.code == 124 and "timed out" or vim.trim(out.stderr or "")
        return notify("Run ended without results: " .. (reason ~= "" and reason or "exit code " .. out.code),
          vim.log.levels.ERROR)
      end
      state.results = session.locate_all(log, results)
      render(buf, state.results)
      report(results)
    end))
  end)
  if not ok then return notify(err, vim.log.levels.ERROR) end
  state.job, state.log = job, log
end

-- Put a session's results on screen, keeping those of lines that did not run
local function merge(buf, state, reply)
  local gone = {}
  if reply.ran then
    for line = reply.ran[1], reply.ran[2] do gone[line] = true end
  end
  for _, result in ipairs(reply.results) do gone[result.line] = true end
  local kept = vim.tbl_filter(function(result) return not gone[result.line] end, state.results or {})
  state.results = vim.list_extend(kept, reply.results)
  render(buf, state.results)
end

local send

-- Ask how to call the function that was just defined, so its lines have values
local function ask_call(buf, state, fn)
  local current = state.session
  local default = current.calls[fn.name] or (fn.name .. (fn.required and "(" or "()"))
  vim.ui.input({ prompt = ("Call %s(%s): "):format(fn.name, fn.args), default = default }, function(call)
    if not call or vim.trim(call) == "" or call == fn.name .. "(" then return end
    if state.session ~= current then return end
    local line = session.locate(current, fn.chunk, fn.line)
    if not line then return notify("The function changed, run it again", vim.log.levels.WARN) end
    current.calls[fn.name] = call
    send(buf, state, { call = call, line = line })
  end)
end

function send(buf, state, request)
  local current = state.session
  session.send(current, request, function(reply)
    if state.session ~= current or not vim.api.nvim_buf_is_loaded(buf) then return end
    if reply.empty then return notify("No code on this line") end
    if not reply.stale then merge(buf, state, reply) end
    local failed = reply.results[#reply.results]
    if reply["function"] and not (failed and failed.error) then
      reply["function"].chunk = reply.id
      return ask_call(buf, state, reply["function"])
    end
    report(reply.results)
  end)
  vim.defer_fn(function()
    if state.session == current and current.busy == request.id then
      notify("Still running. <leader>lc stops it.")
    end
  end, TIMEOUT * 1000)
end

-- Run the statement under the cursor, or the selected lines, in a process that
-- stays open and remembers variables
function M.run_part(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  if vim.bo[buf].filetype ~= "python" then
    return notify("Not a Python file", vim.log.levels.WARN)
  end
  local first, last = vim.fn.line("."), vim.fn.line(".")
  local nested = vim.fn.mode():find("^[vV\22]") ~= nil
  if nested then
    first = vim.fn.line("v")
    if first > last then first, last = last, first end
    vim.api.nvim_feedkeys(vim.keycode("<Esc>"), "nx", false)
  end

  local state = get_state(buf)
  if state.session and state.session.busy then
    return notify("Still running. <leader>lc stops it.", vim.log.levels.WARN)
  end
  stop_job(state)
  if not state.session then
    local started, result = pcall(session.start, runner_command(vim.api.nvim_buf_get_name(buf), "session"),
      function(ended, code)
        if state.session ~= ended then return end
        state.session = nil
        notify(("The Python session ended (exit code %d)"):format(code), vim.log.levels.WARN)
      end)
    if not started then return notify(result, vim.log.levels.ERROR) end
    state.session = result
  end
  send(buf, state, { source = current_source(buf), start = first, ["end"] = last, nested = nested })
end

-- Forget all variables; the next M.run_part starts again from the top
function M.restart(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  local state = get_state(buf)
  if state.session then
    session.close(state.session)
    state.session = nil
  end
  state.results = nil
  clear_marks(buf)
  notify("Session restarted")
end

function M.toggle_auto(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  local state = get_state(buf)
  state.auto = not state.auto
  notify("Run on save " .. (state.auto and "on" or "off"))
end

-- Switch between below the line and end of the line, in every buffer
function M.toggle_position()
  position = position == "below" and "eol" or "below"
  for buf, state in pairs(states) do
    if state.results then render(buf, state.results) end
  end
  notify("Results " .. (position == "below" and "below the line" or "at the end of the line"))
end

---@param opts? { position?: "below"|"eol" }
function M.setup(opts)
  position = opts and opts.position or position
  vim.validate("position", position, function(p) return p == "below" or p == "eol" end, '"below" or "eol"')

  vim.api.nvim_set_hl(0, "PeeklineResult", { link = "Comment", default = true })
  vim.api.nvim_set_hl(0, "PeeklineError", { link = "DiagnosticError", default = true })

  vim.api.nvim_create_autocmd("FileType", {
    group = group,
    pattern = "python",
    callback = function(args)
      local function map(lhs, fn, desc, mode)
        vim.keymap.set(mode or "n", lhs, function() fn(args.buf) end, { buffer = args.buf, desc = desc })
      end
      map("<leader>lr", M.run, "Python: run, show line results")
      map("<leader>ls", M.run_part, "Python: run this statement or selection", { "n", "x" })
      map("<leader>lR", M.restart, "Python: restart the session")
      map("<leader>lc", M.clear, "Python: clear line results, or stop")
      map("<leader>lp", M.toggle_position, "Python: results below / end of line")
      map("<leader>la", M.toggle_auto, "Python: toggle run on save")
    end,
  })
  vim.api.nvim_create_autocmd("BufWritePost", {
    group = group,
    callback = function(args)
      local state = states[args.buf]
      if state and state.auto then M.run(args.buf) end
    end,
  })
end

return M
