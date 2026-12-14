# Using a spirotrace dataset and the page view

This guide is for researchers who have been given a dataset made with spirotrace. "The data holder" below is the person who gave it to you. It has two parts:

1. **Using the dataset.** Nothing to install.
2. **Running the page view yourself**, to see each report page with what was recorded from it. This needs Python, the spirotrace code from GitHub and a project folder from the data holder.

Most people only need part 1.

## 1. Using the dataset

### What you receive

| File | What it is |
| --- | --- |
| `dataset_key_CONTAINS_DATA.xlsx` | Start here. One row per report, one result per measure. |
| `dataset_CONTAINS_DATA.xlsx` | Everything, including each single trial and the status of every value. |

Any file with `_CONTAINS_DATA` in its name holds participant-level data. Keep it on storage approved for the study and do not email it or put it on a personal cloud drive.

### How to read it

Open `dataset_key_CONTAINS_DATA.xlsx`. It has three sheets:

- **Read me**: what a row is, what a blank means and how the values were checked. Read this first.
- **Key values**: the data.
- **Dictionary**: one line for every column in the Key values sheet, with its unit and meaning.

Points that most often catch people out:

- A row is one report, not one person. A participant with two reports has two rows.
- Ratios (FEV1/FVC, RV/TLC, FRC/TLC) are stored as fractions, so 0.70 and not 70.
- A blank cell is never a zero. The Read me sheet lists the reasons a cell can be blank.
- `n_open_errors` and `n_open_checks` count the checks a record still fails after review. A record with open checks is usable; look at it before relying on a single unusual value.
- Columns starting `gli_` were recalculated from the printed values. The others are as printed on the report.

## 2. Running the page view

The page view shows a report page with a box on every value that was read from it. Hovering over a box shows what was recorded and how it got into the dataset. It only reads: looking at pages changes nothing.

### What you need

- A computer you are allowed to hold the study's report PDFs on. The page view shows the original pages, including names and dates of birth.
- Python 3.11 or newer.
- A few hundred MB of disk space for Python packages, plus the project folder.
- You do not need R, Tesseract or git.

Everything runs on your own computer. The page view is served at `127.0.0.1`, which only your computer can reach, and nothing is sent anywhere.

### Step 1: install Python

Download Python 3.11 or newer from <https://www.python.org/downloads/> and install it. On Windows, tick **Add python.exe to PATH** in the installer.

Check it in PowerShell (Windows) or Terminal (macOS):

```powershell
py --version
```

On macOS or Linux use `python3 --version`. It should print 3.11 or higher.

### Step 2: install spirotrace from GitHub

The code is at <https://github.com/hawkek/spirotrace>. You do not need to download it by hand; the second command below fetches it.

Windows (PowerShell):

```powershell
py -m venv "$HOME\spirotrace-env"
```

```powershell
& "$HOME\spirotrace-env\Scripts\python.exe" -m pip install "https://github.com/hawkek/spirotrace/archive/refs/heads/main.zip"
```

```powershell
& "$HOME\spirotrace-env\Scripts\spirotrace.exe" --version
```

macOS or Linux (Terminal):

```bash
python3 -m venv ~/spirotrace-env
~/spirotrace-env/bin/python -m pip install "https://github.com/hawkek/spirotrace/archive/refs/heads/main.zip"
~/spirotrace-env/bin/spirotrace --version
```

The last command should print `spirotrace` and a version number. The first command makes a private Python environment in your home folder, so nothing else on your computer is changed.

### Step 3: set up the project folder

The data holder sends you a project folder. Put it somewhere on approved storage and keep the names inside it exactly as they are:

```text
study/
  spiro.toml                          settings file; must be present (it may be empty)
  reports/                            the report PDFs, with their original file names
  outputs/
    raw/
      stamp.json
      pages.csv
      records_CONTAINS_DATA.csv
      observations_CONTAINS_DATA.csv
      conditions_CONTAINS_DATA.csv
      flags_CONTAINS_DATA.csv
  review/
    events_<initials>.csv             the data holder's review answers
```

What each part is for:

| Part | Needed? | Why |
| --- | --- | --- |
| `spiro.toml` | Yes | The program refuses a folder without one. |
| `outputs/raw/` (all six files) | Yes | What was read from every page, and where on the page. |
| `reports/` | Yes, for the page pictures | Pages are drawn from the PDFs. Without them the page view opens but shows no page. A renamed PDF is not found. |
| `review/events_<initials>.csv` | Recommended | With it you see values as they are in the dataset (confirmed, corrected). Without it you see them as first read, before review. |

You can keep the dataset workbooks anywhere; the page view does not use them.

### Step 4: start it

Replace the path with where you put the folder, and `AB` with your own initials.

Windows:

```powershell
& "$HOME\spirotrace-env\Scripts\spirotrace.exe" review --project "C:\path\to\study" --reviewer AB
```

macOS or Linux:

```bash
~/spirotrace-env/bin/spirotrace review --project "/path/to/study" --reviewer AB
```

Your browser opens the review screen. Click **page view** in the top bar to open the page view. To look at one record, choose it in the record list in the top bar: the left side then lists everything still to check on it and, below that, every value read from it. To read one value through for every record (the stated interpretation, for example), choose it in the list beside the record list. A value the reader did not find on a record is listed as `not on page` and shown on the whole page; type what the page says and press Enter. If the browser does not open, copy the address the command prints (it starts `http://127.0.0.1:`) into your browser.

A line saying `rspiro: absent` is expected and harmless.

### Step 5: use the page view

- Choose a record and a page at the top. `Alt` + left or right arrow moves between records; `Alt` + up or down between pages.
- Hover over a box to see the value's name, the text that was read, the value in the dataset, how it got there and any open checks.
- The colour of a box says how the value stands:

| Box | Meaning |
| --- | --- |
| Green | Read, no check raised |
| Amber | Read, with an open check |
| Blue | Confirmed in review |
| Purple | Corrected in review |
| Light blue | Kept on the reviewer's answer although an error check still names it |
| Red | Blank in the dataset: an open error |
| Black | Blank in the dataset: unreadable, excluded, or reviewers disagreed |
| Dashed grey | Nothing was printed in that position |

- A number on the page with no box was not captured. Names, dates of birth, identifiers and staff names are never captured, by design.
- Tick **only values needing a look** to hide the green and dashed boxes. `B` hides and shows all boxes. The `+` and `−` buttons zoom.
- Values read without a position are listed to the right of the page.

### Looking is safe; answering is not neutral

The page view writes nothing. Clicking a box takes you to the review screen, where you could type an answer. Please do not, unless you have agreed it with the data holder:

- An answer is saved in your copy as `review/events_<your initials>.csv`.
- If your answer differs from the data holder's, the value is marked as a reviewer disagreement, and a later export would leave it blank.

If you think a value is wrong, note the record, the page and the value's name and tell the data holder.

### Step 6: finish

Click **Finish session** in the review screen, or press `Ctrl` + `C` in the PowerShell or Terminal window. This adds one line to `review/sessions_<your initials>.csv` with the start and end time and stops the program.

### What this setup cannot do

- **Re-read the reports** (`spirotrace run`). That needs the study's report layouts, which are not in the public code.
- **Rebuild the dataset** (`spirotrace export`). Not covered by this guide; ask the data holder if you need it.

### If something goes wrong

| Message or symptom | What to do |
| --- | --- |
| `py` or `python3` is not recognised | Python is not installed or not on the PATH. Reinstall it and tick **Add python.exe to PATH**. |
| `spiro.toml: not found; a project folder needs a spiro.toml` | `--project` does not point at the folder that holds `spiro.toml`. Check the path. |
| `no raw store to review` | `outputs/raw/` is missing or incomplete. It needs all six files. |
| `the raw store is not complete` | The run that wrote `outputs/raw/` did not finish, or the folder was copied part way. Ask the data holder for the folder again. |
| `NOTE: the code has changed since spirotrace run` | The dataset was made with another version of the code. The page view still works; see "Which version of the code" below. |
| The page view opens but the page is blank, with "the page could not be drawn" | The PDF for that record is not in `reports/`, or it was renamed. |
| The browser does not open | Copy the `http://127.0.0.1:...` address from the window into your browser. |
| The address stops working | The program was closed. Start it again (step 4). |

### Which version of the code

The Read me sheet of the key-values workbook gives the code version that made the dataset. The install command above fetches the newest code on GitHub. If a newer version cannot open the folder, ask the data holder which version to install.

To remove everything later, delete the `spirotrace-env` folder in your home folder and the project folder.
