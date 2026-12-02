# Outstanding review findings

Review date: 2 December 2026. Scope: pending interface changes and the handover's engineering claims. These findings describe issues and acceptance criteria, not biological-analysis implementation instructions.

## 1. Filename matching is insufficient to identify a staged copy

**Status: unresolved; pending code was not committed.**

The pending project-count change collects direct-child filenames from `download/` and omits a separate Step 1 file from the input count when its filename matches. Matching filenames do not prove that the files represent the same input. Distinct files with the same name can be incorrectly suppressed, including an older staged file after an original input is replaced.

This is a general correctness concern found by source inspection. A collision was not demonstrated in bc05, and the original and staged files were not deleted or rewritten during review.

Acceptance criteria:

- One proven original/staged pair can be represented as one logical input with staging shown separately.
- Distinct same-named inputs must not silently collapse into one.
- The UI must explain whether a number counts logical inputs, physical files or samples.
- Existing symlink/hard-link handling and projects containing only Step 1 files must remain correct.
- Nested directories, renamed inputs, replaced inputs and mixed staged/unstaged content need explicit coverage.
- Counting should not require repeated full-file hashing of large read files on every refresh.

## 2. The staging badge depends on the counting semantics

**Status: pending; not independently accepted.**

The pending frontend change displays a staged count in the status strip and project card. That wording depends on what the backend counts. Align the labels with the agreed definition and verify cases where there are more staged copies than unique original inputs. Review backend/app/projects.py and the associated frontend/src/App.jsx display changes together; neither pending edit is applied to the executable source in this review branch; both are preserved in pending-file-count-changes.patch.

## 3. Recovery, assignment and placement remain distinct

**Status: product requirement; partly implemented in saved-results presentation.**

The existing bc05 metadata records recovery for all three segments, a saved M/Gn result, no separate full-segment assignment artifact and no matching saved tree at the review snapshot. The interface must not equate a missing assignment artifact with an absent segment, or a saved marker call with a full-segment result. Preserve reasons and distinguish not run, not available, failed, insufficient data and unresolved outcomes.

## 4. Public benchmark provenance must remain visible

**Status: implemented in the demonstrated benchmark view; retain in future revisions.**

Public L/S records were independently downloaded and linked by isolate. They were not recovered from original M-only imported sample data. A display populated with these saved benchmark results does not establish that equivalent automatic analysis is integrated into the routine pipeline. Historical archive names containing “validated” do not imply clinical validation.

## 5. Saved-tree display is not tree generation

**Status: explicit limitation.**

The delivered presentation layer renders existing trees, labels and metadata. It does not create new trees or branch support. Marker, full-segment and whole-genome scopes must remain distinct, and absent context must remain explicit. Assignment confidence and recorded branch support answer different questions.

## 6. Release reproducibility and branch cleanliness

**Status: outstanding release review.**

The presentation build used an existing Vite 4.5.14 environment without changing dependencies. A fresh, reproducible dependency/build check remains necessary before a release claim. The application checkout contained uncommitted backend and frontend changes during handover preparation. Those are preserved only as an unapplied review patch and should be reviewed with their owner before inclusion in a release.

## Verification already performed

The handover records a successful frontend build, existing tree/IGV/Step 2 selection/elapsed-time checks, 28 report tests, and two focused saved-tree endpoint checks. Browser checks reviewed the public-record benchmark and existing bc05 outputs. Those checks support the presentation work; they do not validate biological inference, nor do they establish correctness of the uncommitted counting changes.

## Decisions requested from reviewers

Agree on the division of responsibilities between vSNP3 and bdtools; shared result/provenance conventions; honest partial-result and failure states; software maintenance ownership; and the review and validation gates for any future scientific components. The documents are a review starting point, not an assertion that the team should retain the prototype implementation.

## Review-branch verification (2 December 2026)

The new review checkout passed all 30 report/state/tree tests using the existing backend environment. Frontend tree layout (28 assertions), tree view (28), IGV (17), Step 2 selection (26 tests), and elapsed-time checks passed using the original checkout's installed dependencies. Initial attempts with system Python and no frontend node_modules failed for missing FastAPI and phylotree respectively. No clean dependency installation or fresh production build is claimed. These checks do not validate the unapplied counting patch or biological inference.
