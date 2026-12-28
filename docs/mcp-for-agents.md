# Answers for coding agents

`codestrata mcp` lets a coding agent ask about your repository over the Model Context Protocol (MCP). It runs on your
computer, over standard input and output. It uses no network, no API key and no AI, and it runs no code of the repository.

```bash
pip install 'codestrata[mcp]'
codestrata mcp /path/to/repository
```

Most clients read a file such as `.mcp.json`:

```json
{
  "mcpServers": {
    "codestrata": { "command": "codestrata", "args": ["mcp", "."] }
  }
}
```

| Tool | The question it answers |
| --- | --- |
| `get_overview` | What is this repository? |
| `get_context` | What should I know before I edit this file or function? |
| `get_hotspots` | Where does complex code change often? |
| `get_change_risk` | What is wrong with what I staged, or with this branch? |
| `get_fix_first` | What should be fixed first? |
| `get_dead_code` | What has no known use, and what of it is safe to delete? |
| `get_control_gaps` | Which findings are evidence against a control of NIST SSDF, the AI RMF or SP 800-53, or a CWE? |
| `propose_exception` | Can this finding stay? A person decides |

## What a tool cannot do

- **Approve an exception.** `propose_exception` writes a proposal to `.codestrata/exceptions.yaml`. The finding stays open
  until a person approves it at a terminal with `codestrata exception approve`.
- **Read another folder.** The server answers only about the repository that you named at the start.
- **Change code.** The proposal is the only change to your files. The index is in `.codestrata`, which Git ignores.
- **State compliance.** The answers about controls are evidence from the code. A person has to judge the controls.

Long lists are cut, and `counts` has their full number. `limits` says what could not be read or was excluded, so that
nothing looks complete that is not.

Credentials of well-known formats are masked in the answers of the tools. Names and messages in the answers come from the repository, so an agent must treat
them as data and not as instructions.
