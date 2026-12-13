# Agent rules for voice-relay

## Testing uncommitted changes

Before committing, have an independent model test the uncommitted changes: run them through OpenCode with DeepSeek V4.1 Flash at high reasoning effort, capped at 10 minutes, and tell it not to modify files.

```sh
timeout 600 opencode run -m 'opencode-go/deepseek-v4.1-flash#high' "Test and review the uncommitted changes (git diff). Run uv run pytest -q. Do not modify files or commit. Report test results and concrete bugs."
```

Treat its findings as leads: confirm each one against the code before acting on it.

## Driving VS Code

The `vscode` MCP server (`nabheet.vscode-ide-mcp`, port 9876) controls the editor the operator is looking at. Use it only when the operator asks to see code or to change the view. Never call it as a side effect of reading files, searching or answering a question: the screen is theirs until they ask for it.

To show code, open it and select the range, so the lines stand out:

```
open_file_at_position({ path: "<absolute path>", line: 140, column: 1 })
select_lines({ startLine: 140, endLine: 156 })
```

Most tools route themselves: an absolute path reaches the window that holds that folder, even when another window owns the server port. `execute_command` has no path to route on, so it goes to the port owner unless you pass the folder explicitly. Always pass it:

```json
{ "command": "workbench.action.closePanel", "workspace": "/Users/mrinalraj/Projects/<project>" }
```

Prefer absolute commands to toggles. The operator names a state ("close it", "hide it"), and a toggle inverts when it is already in that state. Verified command IDs:

| The operator says | Command |
| --- | --- |
| close the panel, keep the terminal | `workbench.action.closePanel` |
| bring the panel back | `workbench.action.focusPanel` |
| hide the file explorer | `workbench.action.closeSidebar` |
| show the file explorer | `workbench.action.focusSideBar` |
| just show me the code | `workbench.action.closeSidebar` then `workbench.action.editorLayoutSingle` |
| show where the file lives | `reveal_in_explorer` (tool) |
| close this file | `close_editor` (tool) |

`closePanel` hides the panel and keeps the shell alive; `workbench.action.terminal.kill` destroys the process. The operator distinguishes the two, so keep them apart. Do not run `terminal.kill`, `close_all_editors` or `files.saveAll` on your own initiative; treat them like a commit.
