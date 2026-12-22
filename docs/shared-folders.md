# Windows Shared Folders

A library can watch a shared folder on a file server directly over SMB, without Power Automate. Files are processed as ordinary documents: text extraction, OCR for scans and drawings, then indexing. Drawing recognition is not applied.

## Create the library

1. Choose **SharePoint 文件夹** when creating a knowledge base and set the access scope. Synced files are readable by everyone who can read the library.
2. Under **文件来源** select **Windows 共享文件夹**.
3. Enter the full UNC path of the folder, for example `\\server\share\folder`. A mapped drive letter such as `Y:` belongs to one person's Windows profile and is not accepted.
4. Enter an account that may read the folder. Include the domain, as `DOMAIN\user` or `user@domain`. The account needs the *access this computer from the network* right on the file server.
5. Click **测试目录和文件读取**. It lists the folder, reads one file and reports the first names, the folders, and any subfolder it could not read.
6. Pick a frequency and save.

The password is encrypted on the server with the same key as the other connection credentials. The settings page never shows it again. Changing the path or the account requires entering the password again; a stored password is never carried over to a different path or account. A library cannot switch between a shared folder and a cloud folder. Create a new library instead.

## What is synced

- Every supported file under the folder and its subfolders: PDF, Word, Excel, PowerPoint, text, Markdown, CSV, images and Outlook items. Other types are skipped.
- A file is read again only when its size or modified time changes. Each round lists the folder and compares it with the synced copies, so a large folder costs little when nothing changed.
- Files up to 50 MiB (100 MiB for presentations).
- A round reads the root files first, then each subfolder in name order. **每轮最多同步的文件数** limits downloads per round and the rest continues in the next round.
- **只同步此路径下的文件** narrows the scope to a subfolder. Enter it relative to the shared folder path, with `/` between names, for example `Project A/Drawings`.
- **移除规则** removes the local copy when a file leaves the folder. Nothing is removed in a round that could not read every subfolder; the run reports the subfolders instead.
- Symbolic links and junctions are not followed.

## What the server needs

The container must reach the file server on TCP 445 and resolve its name. The messages on the settings page tell these cases apart: a rejected account or password, an account without permission, a path that does not exist, and a server that cannot be reached. A file that is open in another program is retried in the next round.

Each library keeps its own SMB connections, opened with its own account for the duration of a round or a test.
