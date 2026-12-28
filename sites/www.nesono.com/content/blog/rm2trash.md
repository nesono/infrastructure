---
title:       "Nesono-Bin Bashtils RM to Trash Now with Put Back Support"
type:        blog
date:        2011-07-05
draft:       false
promote:     true
sticky:      false
aliases:     [ /node/357, node/357 ]
blog categories: [ "zsh", "os x", "programming", "operating systems" ]

---

I just changed my helper script, which moves the specified files into Trash instead of deleting them directly to use the Finder by calling AppleScript. This change now enables the Put Back feature from Mac OS X Trash, which was not available using the method before. Get a copy from [github](https://github.com/nesono/nesono-bin/blob/master/bashtils/rm2trash.darwin) and enjoy. Apart from that, I fixed the behaviour for symbolic links pointing to files with whitespaces (nobody does such things, but now you could).

Cheerio,  
iss
