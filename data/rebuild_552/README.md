# TSE 552-symbol clean rebuild

This rebuild starts from the supplied 586-symbol audit table and retains exactly the 552 rows where `proposed_exclude` is false.

## Install
`pip install pandas numpy requests`

## Run
`python build_552_causal_dataset.py --universe all_symbols.csv --out tse_552_rebuild`

The script resolves exact ticker matches through TSETMC, downloads raw (`a=0`) and adjusted (`a=1`) daily chart histories, archives corporate-action payloads, and computes 89 explicitly named trailing/current-day features plus 20/40/60-session forward-return targets. It resumes from per-symbol compressed raw caches.

## Safety
- Input CSV is never modified.
- All outputs go into the selected output folder.
- Ambiguous symbol matches are not guessed.
- Raw and adjusted prices are retained separately.
- A build is marked `BUILT_NEEDS_EXTERNAL_QA`, not certified. A separate walk-forward leakage audit and reconciliation of TSETMC adjustment events are still required.
- Current 552 universe survivorship bias is not solved by this rebuild.
