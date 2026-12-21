# CLAUDE.md

## Tests

pytest is not installed. Run the suite with unittest from the `tests` folder:

```
cd tests && PYTHONPATH=.. ../.venv/bin/python -m unittest discover -s .
```

Test files import helpers with `from fakes import ...`, so `python -m unittest tests.<module>` from the repository root fails.

## macOS 27 and UTM's files

macOS 27 denies wn-agent and the terminal access to UTM's folders without asking. The user turns on a UTM switch in System Settings > Privacy & Security > Files & Folders. `wn agent fix` guides them.

macOS ties that switch to one build of wn-agent.app. After a rebuild the old record makes macOS undo the switch within seconds, until `tccutil reset SystemPolicyAppDataDetailed com.wn.agent` clears it. `build_app` runs this after each build.
