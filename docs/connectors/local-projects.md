# Local Projects

Local Projects lets Kyrex Chat read a selected text file on a paired PC and
prepare an edit for review. The runner works in Linux or Windows Subsystem for
Linux (WSL). It connects to Kyrex over outbound HTTPS. Keep the PC awake and
the runner open while you want to access the project.

## Pair a folder

1. In Kyrex Chat, open **Connections → Local Projects**. Enter a display name
   such as **Harper AI** and create a pairing code.
2. On the PC, open WSL. From your updated Kyrex checkout, run the following
   command with your project folder.

   ```bash
   python3 kyrex-cloud/local_project_agent.py ~/Harper_ai --pair --allow-edits
   ```

3. Enter the code when the runner prompts you. Return to **Local Projects**
   and refresh the project status.
4. On subsequent starts, use the same folder with `--allow-edits`. Pair again
   if you revoke or replace the connection.

Leave out `--allow-edits` to share a read-only project. **Disconnect** in Chat
revokes the device credential. Stopping the runner takes the project offline.
Pairing a folder again with the same project name replaces its prior pairing.

## Try a read and an edit

Open an ordinary Kyrex Chat or your Overwatcher conversation:

- `Local project Harper AI: read index.html`
- `Local project Harper AI: explain index.html -- Where does the mic restart after a reply?`
- `Local project Harper AI: edit index.html -- Change the mic button label to Speak now`

For an edit, select **Apply reviewed edit** on the card that shows the file and
complete diff. The PC checks the original file hash before applying the exact
reviewed change. If the file changed in the meantime, ask for a fresh review.
If the outcome is unknown, read the file again before requesting another edit.

This version supports explicitly named UTF-8 text files up to 192 KiB and one
reviewed replacement at a time. Symlinks, hidden paths and common credential
files are excluded. The folder’s absolute path stays on the PC. File snapshots
and review payloads are encrypted in Kyrex’s task database. A local read
presents the text in an authenticated Chat card. Asking a model to explain or
edit the file shares that selected file with your configured model.
