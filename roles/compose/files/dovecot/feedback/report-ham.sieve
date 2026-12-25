require ["environment", "imapsieve", "vnd.dovecot.pipe", "copy"];
if not environment :is "imap.mailbox" ["Junk", "Trash", "Drafts", "Sent"] {
  pipe :copy "learn" ["ham"];
}
