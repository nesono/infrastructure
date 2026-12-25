require ["environment", "imapsieve", "vnd.dovecot.pipe", "copy"];
if not environment :is "imap.mailbox-from" "Junk" {
  pipe :copy "learn" ["spam"];
}
