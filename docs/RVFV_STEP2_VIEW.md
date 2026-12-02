# RVFV Step 2 saved-results view

RVFV projects open Step 2 on **Typing & phylogenetic context**. **Whole-genome comparison** is a separate tab retaining the existing build/list controls and reference requirements. Project and mode changes reset the tab appropriately; FMDV still opens on VP1.

The run-wide results component moved from Step 1 to Step 2. It displays saved M/Gn lineage counts, unresolved-call reasons, L/M/S assignments and saved confidence labels, concordance counts, sample/run report links and the existing presentation-only report generator. Missing samples remain in the denominator. Confidence is not recomputed.

`GET /api/projects/{project}/rvfv/trees` renders existing comparison trees using the report renderer. It makes no jobs and writes no analysis files. Existing topology, panel/published context labels and metadata are retained. A separate disclosure lists all saved internal-node labels, including labels suppressed by the figure's display thresholds. Unknown support methods remain unknown. No matching saved tree produces an explicit empty state. A full-segment tree is not described as a Gn marker tree.

Experimental status and provenance stay visible. Discordance requires review; it is not reported as confirmed reassortment. No caller, classifier, reference selection, analysis thresholds or inference procedure is changed by this patch.

Validation: frontend production build; existing tree, IGV, Step 2 selection and elapsed-time checks; 28 report tests; two new saved-tree endpoint checks for empty state, metadata escaping, unchanged inputs and no launched jobs. Browser verification on the saved public-record benchmark checked 237 rows, aggregate counts, 19 rendered tree panels and both Step 2 tabs. No analysis run was launched.

Deployment uses the server's already-installed Vite 4.5.14 environment; dependency versions were not changed. Other uncommitted project-count changes were left intact and are not part of this commit.
