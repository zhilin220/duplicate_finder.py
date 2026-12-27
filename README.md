# Duplicate File Finder

A small Windows app that finds files with exactly the same contents, whatever they are called, and moves the copies you choose to the Recycle Bin.

It is one Python file and needs nothing installed beyond Python itself.

## How to run it

1. Install [Thonny](https://thonny.org) (or Python 3.10 or newer) on Windows.
2. Open `duplicate_finder.py` in Thonny and press F5.
3. Choose a folder and press **Scan**.
4. Tick the copies you don't want, then press **Move ticked to Recycle Bin**.

## Ticking many files at once

Each of these leaves one copy in every set:

- **Best name** keeps normal names, and ticks `(1)`, `- Copy` and random-looking names first
- **Newest** keeps the most recently changed copy
- **Oldest** keeps the oldest copy

## Safety

- The last copy in a set can't be ticked.
- Files in cloud folders (OneDrive, Dropbox, Google Drive and others) and on shared or network drives can be looked at but never deleted, even when they appear as an ordinary folder. A folder synced by a service that doesn't register with Windows may not be recognised.
- Files that look like part of a game, app, program or project are marked as risky, and the buttons above skip them. This is a guess, so look through the list before deleting.
- Files that changed since the scan are left alone.
- Windows is asked to warn you before anything is deleted permanently.

It only finds exact copies. The same photo or video saved at another size or in another format counts as a different file.
