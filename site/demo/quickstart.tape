# Regenerate from the repository root with VHS (https://github.com/charmbracelet/vhs):
#   vhs docs/demo/quickstart.tape
# It needs the tool installed (pip install coordledger) and writes docs/demo/quickstart.gif.
Output docs/demo/quickstart.gif

Set Shell "bash"
Set FontSize 15
Set Width 1280
Set Height 600
Set Padding 20
Set Framerate 12
Set TypingSpeed 35ms
Set Theme "Builtin Dark"

Hide
Type "export PS1='$ ' && clear"
Enter
Show

Type "# agent-a wants to deploy; agent-b has not acknowledged yet"
Enter
Type `coordledger gate agent-a-20261014-api-deploy --ledger examples/two-agent-ledger --now 2026-10-14T14:05:00Z; echo "exit status $?"`
Enter
Sleep 8s
