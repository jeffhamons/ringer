# Workers' zsh reads its startup files here instead of $HOME, so a login shell
# does not load back the keys those files export. /etc/zprofile has just
# reordered PATH; put back the one ringer passed.
[ -n "$RINGER_WORKER_PATH" ] && export PATH="$RINGER_WORKER_PATH"
