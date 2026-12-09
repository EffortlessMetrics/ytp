# Shell arguments and source shortcuts

YTP does not require quotation marks around a source. Your shell decides how a
command is split into arguments before YTP runs. These query-free forms can be
entered without quotes in Bash, zsh, PowerShell, and Windows Command Prompt:

```sh
ytp youtube.com/@CHANNEL
ytp youtube.com/@CHANNEL/streams
ytp youtu.be/VIDEO_ID
ytp https://www.youtube.com/@CHANNEL
ytp youtu.be/VIDEO_ID --to ./downloads
```

Replace the uppercase placeholders with the real handle or video ID. YouTube
links accept an omitted `https://`. Other supported sites require an HTTP(S)
URL. A channel creates or continues an archive; a video downloads directly.

## When to quote

| Argument | Practical form | Reason |
| --- | --- | --- |
| Simple channel URL | `youtube.com/@CHANNEL` | Its `@` is inside the argument, where it is literal. |
| Query-free video link | `youtu.be/VIDEO_ID` | It has no query operators or wildcard characters. |
| Handle alone | `"@CHANNEL"` | PowerShell treats an initial `@` as splatting syntax. Bash and zsh also accept the unquoted handle. |
| Watch or playlist URL | `"https://www.youtube.com/watch?v=VIDEO_ID&list=PLAYLIST_ID"` | `&` can separate commands; `?` is a filename wildcard in Bash and zsh. |
| Destination containing spaces | `"./channel archive"` | It must arrive as one argument. |
| yt-dlp format expression | `"bv*[height<=1080]+ba/b"` | Its wildcard and operator characters belong to the format expression. |

Quote query-string URLs even when they work unquoted in your current shell.
Default zsh can reject an unmatched `?` pattern; Bash can expand a matching one.
Double quotes cover the examples above across these shells. They are not a
universal literal escape for every possible string: PowerShell and Unix shells
still interpret some expressions, including variable references, inside them.

YTP cannot reconstruct a URL after the shell has split, expanded, or discarded
part of it. Shell behavior is documented in
[PowerShell argument parsing](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_parsing?view=powershell-7.6),
[Bash quoting](https://www.gnu.org/software/bash/manual/html_node/Quoting.html),
[zsh filename generation](https://zsh.sourceforge.io/Doc/Release/Expansion.html#Filename-Generation),
and [Windows Command Prompt](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/cmd).

Examples are kept on one line so they do not depend on a shell's continuation
character. Bash uses a trailing backslash; PowerShell uses a backtick.

## Sources and native options

Ordinary YTP options can come before or after the source:

```sh
ytp --recipe mp3 youtu.be/VIDEO_ID
ytp youtu.be/VIDEO_ID --recipe mp3
```

`--system-certs` selects verified system certificate trust for that invocation;
`--no-system-certs` returns to upstream defaults if the configuration enables it.
These options also work with `engine install`, `engine update`, and raw `run`.
See [certificate trust](configuration.md#certificate-trust) for CA configuration
and the distinction between trust selection and a certificate or hostname error.

Arguments after a source's `--` separator go to the managed yt-dlp option
allowlist. Within an archive, omitting the source continues its saved work:

```sh
ytp youtu.be/VIDEO_ID -- --format "bv*[height<=1080]+ba/b"
ytp -- --format "bv*[height<=1080]+ba/b"
```

An eleven-character video ID is also accepted as a source. If it starts with
`-`, the short-link form avoids confusing it with an option:

```sh
ytp youtu.be/-abcdefghij
```

Quoting the ID does not stop it being interpreted as an option. A single-hyphen
ID can also be escaped explicitly when no source has been supplied yet:

```sh
ytp -- -abcdefghij
ytp get -- -abcdefghij
```

Put YTP options before this separator; arguments after the escaped source go to
the managed yt-dlp allowlist. Tokens starting with `--` still select native
options for no-source continuation. Use the short-link form for an ID that
itself starts with two hyphens.

For unrestricted upstream options, use `ytp run -- ...`. Managed commands retain
control of output paths, completion events, and archive accounting.
