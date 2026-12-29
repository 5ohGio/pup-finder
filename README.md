# PUP Finder

A Windows desktop tool that scans a remote computer for potentially unwanted programs (PUPs), mainly browsers and browser add-on apps such as OneStart, Wave Browser, OneLaunch and Shift. It then removes the files an analyst selects.

![PUP Finder showing three test decoys found for a demo user](docs/screenshot.png)

These programs often install per user, without admin rights. That spreads traces across every profile on a machine: AppData, Downloads, Desktop, Documents, the registry, startup entries and scheduled tasks. PUP Finder checks those places in one scan.

## What it does

- Scans every user profile over the `C$` share for matching folders, executables and downloaded installers.
- Checks uninstall entries, Software keys, Run keys and scheduled tasks with one PowerShell remoting call.
- Temporarily loads the registry hives of logged-off users, so their entries are not missed, then unloads them.
- Reads what to look for from [`pup_definitions.txt`](pup_definitions.txt), so adding a product needs no code change.
- Exports results to CSV and keeps a running history of scans and removals.

## Safety

- Nothing is removed until you select it and confirm a list of exact paths.
- Removal is limited to paths inside the remote `Users` folder.
- **PUP Finder never deletes or edits registry entries, startup entries or scheduled tasks.** It only reports them, so you can review and remove them yourself. During a scan it temporarily loads the registry hives of logged-off users to read them, then unloads them.
- Before deleting folders, it force-stops any programs running from them on the remote computer. Unsaved work in those programs is lost.
- Selecting a folder or executable removes every folder found for that product in that user's profile. Removal is permanent.
- Matching is by name, so review each finding before removing it.

## Requirements

- Windows with Python 3 (standard library only). The unit tests were run on Python 3.12 and 3.14.
- Admin rights on the target, access to its `C$` share, and PowerShell remoting enabled

## Run it

```
python pup_finder.py
```

Enter a computer name and select **Scan**. To scan your own PC, start PUP Finder from an administrator window, turn on PowerShell remoting and enter `localhost`. Without administrator rights, Windows refuses the connection and the scan is marked incomplete.

`PUPFinder_history.csv` is created next to the script. It records computer names, user names and paths, so keep it out of source control. The included `.gitignore` does this.

## Design notes

- Profile scans and the registry query run in parallel, because both mostly wait on the network.
- Each directory is read once rather than checked file by file, which reduces round trips over SMB.
- The registry data is filtered on the remote computer, so only likely matches are sent back.
- If part of a scan fails, the rest still reports. The failed part is listed as `NOT SCANNED`, and the scan is marked **incomplete** instead of clean, both on screen and in the history.

## Testing status

I tested earlier versions of this tool, and tested this version on a single Windows virtual machine by scanning `localhost`.

The unit tests cover definition parsing, name matching, computer name validation, incomplete scans and a profile scan of a temporary folder:

```
python -m unittest discover tests
```

Checked on Windows with version 0.6.4, using decoy files on the same PC:

- [x] The app displays correctly in light and dark mode
- [x] A complete scan of `localhost` finds a decoy folder, executable and installer
- [x] CSV export contains the findings
- [x] Removing the decoy folder and installer works, and the next scan finds nothing
- [x] The scan history opens from the app
- [x] A logged-off user's registry hive is loaded for the scan and unloaded afterwards

Checked on Windows with version 0.6.2:

- [x] A scan is marked incomplete when the remote PowerShell connection is refused

Not tested with this version: scanning a separate computer over the network.

## Authorized use

Use this only on computers you are authorized to administer.

## How this was built

Built with AI assistance. I defined the problem, requirements and workflow, and used AI to help write the code.

## License

[MIT](LICENSE)
