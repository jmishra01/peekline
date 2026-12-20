# peekline

A Neovim plugin that runs the current Python file and shows what each line
produced as ghost text. Your file is never changed.

```
prices = [12.5, 8.0, 20.0]
→ [12.5, 8.0, 20.0]
total = sum(prices)
→ 40.5
for p in prices:
→ p = 12.5, 8.0, 20.0  (×3)
    print(p * 2)
    → prints 25.0, 16.0, 40.0  (×3)
total / 0
✗ ZeroDivisionError: float division by zero
```

Or at the end of the line:

```
total = sum(prices)  → 40.5
```

> **The whole file really runs**, including file writes, deletes and network
> calls.

## Requirements

- Neovim 0.11 or later
- Python 3.8 or later, on macOS or Linux

## Install

With [lazy.nvim](https://github.com/folke/lazy.nvim):

```lua
{
  "jmishra01/peekline",
  ft = "python",
  opts = {
    position = "below", -- or "eol", for the end of the line
  },
}
```

## Keys

Set in Python buffers only.

| Key | Action |
|---|---|
| `<leader>lr` | Run the whole file and show the results |
| `<leader>ls` | Run only the statement under the cursor, or the selection |
| `<leader>lR` | Restart the session that `<leader>ls` uses |
| `<leader>lc` | Clear the results, or stop what is running |
| `<leader>lp` | Switch between below the line and end of the line |
| `<leader>la` | Turn run on save on or off for this file |

## Running part of a file

`<leader>ls` runs code in a Python session that stays open and remembers your
variables, so slow steps such as loading data run only once.

- The first time, everything above the statement runs too. After that, only the
  part you pick runs.
- On a function, it loads your latest version, then asks how to call it and
  shows the values inside. Press `<Esc>` to load it without a call.
- Calling a function again replaces all the results inside it, so they always come
  from the latest run.
- With a selection, it runs the selected statements, including ones inside a
  loop or `if`.
- There is no time limit. `<leader>lc` stops the code and keeps the variables.
- Variables stay until you restart, even after you change or delete the code
  that made them. Changes to imported files also need a restart.

`<leader>lr` always starts fresh and does not touch the session.

## How it behaves

- Runs the buffer as it is on screen, including unsaved changes.
- Uses the nearest `.venv` above the file, otherwise `python3`.
- `<leader>lr` stops after 10 seconds and shows what it had so far.
- Results stay while you edit and move with their line. Changing a line removes
  only its own result; the others may be out of date until you run again.
- Shows the first four values of a repeated line, then the latest one.
- With `eol`, results that don't fit beside the code go below the line.

Not shown: `if` and `while` conditions, updates such as `d["x"] += 1`, and
output from other programs the script starts. Scripts can't read keyboard input.

## Colours

Results use `PeeklineResult` (linked to `Comment`) and errors use
`PeeklineError` (linked to `DiagnosticError`).

```lua
vim.api.nvim_set_hl(0, "PeeklineResult", { fg = "#9399b2", italic = true })
```
