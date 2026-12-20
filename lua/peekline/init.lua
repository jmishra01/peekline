-- Run the current Python buffer and show each line's result below it as virtual text
local M = {}

local TIMEOUT = 10 -- seconds

---@type "below"|"eol" below the line, or at the end of it
local position = "below"

local ns = vim.api.nvim_create_namespace("peekline")
local group = vim.api.nvim_create_augroup("peekline", { clear = true })

---@class peekline.State
---@field edits integer bumped on every edit, so results of older text are dropped
---@field job? vim.SystemObj
---@field auto? boolean run on save
---@field results? table[] what is on screen, kept to redraw it in the other position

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
  local state = { edits = 0 }
  states[buf] = state

  local function changed()
    state.edits = state.edits + 1
    state.results = nil
    clear_marks(buf)
  end
  vim.api.nvim_buf_attach(buf, false, {
    on_lines = changed,
    on_reload = changed,
    on_detach = function()
      if state.job then state.job:kill("sigkill") end
      states[buf] = nil
    end,
  })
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

function M.clear(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  local state = get_state(buf)
  if state.job then
    state.job:kill("sigkill")
    state.job = nil
  end
  state.results = nil
  clear_marks(buf)
end

function M.run(buf)
  buf = buf or vim.api.nvim_get_current_buf()
  if vim.bo[buf].filetype ~= "python" then
    return notify("Not a Python file", vim.log.levels.WARN)
  end
  M.clear(buf)

  local state = get_state(buf)
  local edits = state.edits
  local path = vim.api.nvim_buf_get_name(buf)
  local runner = vim.api.nvim_get_runtime_file("lua/peekline/runner.py", false)[1]
  local source = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n") .. "\n"

  local job
  local ok, err = pcall(function()
    job = vim.system({ find_python(path), runner, path, tostring(TIMEOUT) }, {
      stdin = source,
      -- The runner stops itself; this is for when it is too stuck to do so
      timeout = (TIMEOUT + 2) * 1000,
    }, vim.schedule_wrap(function(out)
      -- Cleared, or started again, since
      if state.job ~= job then return end
      state.job = nil
      if state.edits ~= edits or not vim.api.nvim_buf_is_loaded(buf) then return end

      local decoded, results = pcall(vim.json.decode, out.stdout or "")
      if not decoded then
        local reason = out.code == 124 and "timed out" or vim.trim(out.stderr or "")
        return notify("Run ended without results: " .. (reason ~= "" and reason or "exit code " .. out.code),
          vim.log.levels.ERROR)
      end
      state.results = results
      render(buf, results)

      local final = results[#results]
      if not final then
        notify("Finished, nothing to show")
      elseif final.error then
        notify("Stopped at line " .. final.line, vim.log.levels.WARN)
      end
    end))
  end)
  if not ok then return notify(err, vim.log.levels.ERROR) end
  state.job = job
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
      local function map(lhs, fn, desc)
        vim.keymap.set("n", lhs, function() fn(args.buf) end, { buffer = args.buf, desc = desc })
      end
      map("<leader>lr", M.run, "Python: run, show line results")
      map("<leader>lc", M.clear, "Python: clear line results")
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
