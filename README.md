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
| `<leader>lr` | Run the file and show the results |
| `<leader>lc` | Clear the results, and stop the script if it is running |
| `<leader>lp` | Switch between below the line and end of the line |
| `<leader>la` | Turn run on save on or off for this file |

## How it behaves

- Runs the buffer as it is on screen, including unsaved changes.
- Uses the nearest `.venv` above the file, otherwise `python3`.
- Stops a script after 10 seconds and shows what it had so far.
- Editing the file clears the results, so they are never out of date.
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
