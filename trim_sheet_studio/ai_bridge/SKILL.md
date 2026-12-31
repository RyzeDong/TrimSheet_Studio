# Trim Sheet Studio — AI / MCP Agent Operating Guide

Use this skill whenever an AI agent (via Blender MCP or Python bridge) needs to partition a Trim Sheet texture, assign regions to a 3D mesh, auto-slice sub-regions without creating N-gons, and verify UV health.

## Mapping rules (schema v1.3)

Read `get_region_rules` and the intended geometry before assigning. Assigning regions
(`assign_faces_region`) and rotating UV orientation (`rotate_or_flip_faces`) never alter
mesh dimensions. Automatic panel resizing runs on `apply_trim_sync` (and `set_region_rules`
sync / `tss.fix_issues`) across ALL four `tile_mode`s via `resize_mode` (or the mutually
exclusive scene toggles `适配单块尺寸` / `适配连续尺寸`, both off by default):
- `"NONE"` (default): preserve mesh geometry and report target `density_errors` when off-density.
- `"SINGLE"`: resize eligible independent rectangular panels or coplanar welded `R × C`
  rectangular grids (anchored to Object Origin / pivot without drifting!) to 1x region
  `physical_size_m` (`W × H`, 0 cuts) regardless of `tile_mode`.
- `"CONTINUOUS"`: resize eligible independent panels or coplanar welded `R × C` grids
  (pivot-anchored) to exact region size on non-tiling axes and integer tile periods on
  tiling axes (`TILE_U` -> `k·W × H`, `TILE_V` -> `W × m·H`, `TILE_UV` -> `k·W × m·H`,
  `FIT_LOCKED` -> `W × H`) and slice cleanly along period lines.
Ineligible faces (non-coplanar / non-grid welded shapes, non-rectangles, locked/structural
edges, active links, or shared meshes) safely skip resizing with `resize_skipped` /
`warnings` while still slicing and updating UVs.
Set `fixed_height=true` on `TILE_U` for a height-constrained band. Set `stretch=true`
on `TILE_UV` for vertical redistribution. Use `repeat` for orientation and `crop` for
partial cycles. Asset names alone cannot distinguish a single carving from a repeated
border. Preserve field locks, check `density_errors`, and inspect `resized` /
`resize_skipped` in `preview_trim_cuts` before updating existing objects.

## Offline access

For an installed extension (Blender 4.2+), resolve the module prefix dynamically from
`bpy.types.TSS_PT_main_3d.__module__.split(".ui.")[0]` and append `.ai_bridge.api`.
Read `get_region_rules(region_id, image_name)` first. Use
`set_region_rules(region_id, changes, image_name, preview=True)` to inspect the proposed
values, impacts and conflicts. Submit the same patch without preview only for an authorized
change. A write can update unselected objects in the current file. Always check `ok`,
`blocked`, `updated` and `skipped`. Respect per-field locks. Do not submit a replacement
layout for a single-field change. The API runs locally and does not start a model or service.

## Processing marks and the SD handoff (0.8.6)

Use a named Image with a known layout. `enable_processing(image_name)` opts in once and returns
`sheet_uuid` and `edit_revision`. A copied Image initially shares the original UUID. Have the
artist assign a new identity to the copy before editing it. That action clears its SD binding.
Do not modify Image properties directly. Only the Studio sync action publishes to Designer.

1. Call `list_processing_targets(sheet_uuid)`. Match the requested region by UUID and semantics.
   Check `effective_rect_uv`, `atlas_size_mm`, `neighbours`, `locked`, `manual` and `unresolved`.
   Neighbours describe raw shared intervals. Padding can prevent a shared cut.
2. Call `get_processing_marks(sheet_uuid, region_uuid=None)` before editing. Omit the region
   filter to see conflicts on deleted regions. Each conflict retains the original mark, region
   data, reason and candidate rebindings. A split edge may have new IDs linked by `source_id`.
3. Prepare a batch with unique, stable mark IDs. Use `add` with full `values`, `update` with
   changed values or `delete` with only the ID. To change shape or anchor, use `replace: true`
   and supply every needed field. Use `resolve` for an explicitly reviewed conflict or
   `disable` to discard its stored mark after review. Never write `id`, `origin`, `source_id`
   or `locked` inside `values`. Only artists can lock, unlock or modify manual marks.
   `skip_locked: true` explicitly leaves protected marks untouched. Check the returned `skipped`.
4. Run `preview_processing_patch(sheet_uuid, expected_revision, operations)`. Check `ok`,
   `changed`, `skipped` and remaining `conflicts`. Invalid batches leave the entire sheet intact.
   After approval, pass the exact operations, revision, `preview_hash` and a new `operation_id`
   to `apply_processing_patch`. Reuse those same arguments for a network retry. A prior success
   returns `replayed: true`. A stale revision or changed hash requires a fresh read and preview.
   Never silently discard a manual change. Each successful batch is one Blender undo step.

Example for an identified 1024 mm wide panel with clear interior space

```python
from uuid import uuid4

state = tss_api.list_processing_targets(sheet_uuid)
revision = state["edit_revision"]
ops = [{"op": "add", "id": "panel-seam-01", "values": {
    "anchor": "REGION", "region": region_uuid, "shape": "H_LINE",
    "start": [0.25, 0.5], "end": [0.75, 0.5],
    "kind": "GAP_BEVEL", "gap_mm": 4, "bevel_mm": 3, "depth_mm": 3,
    "dust": "ADD", "dust_mm": 8, "strength": 0.7
}}]
check = tss_api.preview_processing_patch(sheet_uuid, revision, ops)
if check["ok"] and not check["skipped"] and not check["conflicts"]:
    request_id = str(uuid4())
    result = tss_api.apply_processing_patch(sheet_uuid, revision, ops, check["preview_hash"], request_id)
```

Coordinates use the region's full rectangle with a lower-left origin. Keep the complete
effect inside the effective rectangle. Use `start` and `end` for `H_LINE`, `V_LINE` and
`LINE`. Use `center` and `radius_mm` for `CIRCLE` or `ARC`. An arc also takes `start_deg`
and positive `sweep_deg` up to 360, counterclockwise from +U. Use `center`, `width_mm`
and `height_mm` for `RECT` and add `radius_mm` for `ROUND_RECT`. A single mark describes
one half-open interval `[t0, t1)` along the path, defaulting to the entire path.

For `BORDER` and `SHARED`, supply `side` (`LEFT`, `RIGHT`, `BOTTOM`, `TOP`) and the matching
vertical or horizontal shape. Omit endpoints. A shared edge also requires `other` (neighbour UUID).
Both use fractions of the owner's entire edge increasing toward +U or +V. Avoid duplicate
geometry bevels. Use `kind` = `GAP`, `BEVEL`, `GAP_BEVEL` or `NONE`. Use `dust` = `AUTO`,
`ADD`, `EXCLUDE` or `ONLY` with `dust_side` = `LEFT`, `RIGHT` or `BOTH`. Dust-only effects
leave the height unchanged. Use positive widths in millimetres and a strength in (0, 1].

## Assignment workflow

1. **Read or Define the Trim Sheet Layout**
   - Call `tss_api.get_trim_layout()` to inspect existing regions, physical sizes (`physical_size_m`), and `ai_meta` semantic roles (`wall_base`, `wall_body`, `trim_molding`, `bevel_edge`, `panel`, `cornice`, `frame`, `pipe`, `grate_tile`, `vent_decal`, `generic_trim`) plus optional Substance Designer / AI bevel handoff fields (`bevel_edges`: subset of `["TOP", "BOTTOM", "LEFT", "RIGHT"]`, `bevel_angle_deg`: e.g. `45.0`, `bevel_width_px`: pixel width of each beveled edge on the sheet).
   - If the user provides a brand-new Trim texture image (without an existing layout), visually identify its rectangular strips/blocks, convert pixel rects into `[u0, v0, u1, v1]` normalized coordinates (bottom-left origin), populate `ai_meta` (including `bevel_edges` / `bevel_angle_deg` / `bevel_width_px` when authoring 45° Ultimate Trim sheets), and call `tss_api.set_trim_layout(layout_dict, image_name=...)`.

2. **Inspect the Target Mesh (Never Dump Raw Vertices)**
   - Call `tss_api.analyze_mesh_groups(obj_name)` to obtain clustered face groups with `normal_class` (`TOP`/`BOTTOM`/`VERTICAL`), `height_band` (`BOTTOM`/`MIDDLE`/`TOP`), `approx_strip_height_m`, `quad_ratio`, `current_sheet_id`, `current_region_id`, and `face_indices`.

3. **Match Groups to Trim Regions & Assign IDs**
   - Match each face group against `layout["regions"]` using:
     - `normal_class` vs `ai_meta.preferred_normal`
     - `height_band` (`BOTTOM` -> `wall_base`, `MIDDLE` -> `wall_body`/`panel`, `TOP` -> `cornice`/`trim_molding`)
     - `approx_strip_height_m` vs `physical_size_m[1]` (pick closest height to preserve texel density!)
   - Call `tss_api.assign_faces_region(obj_name, group["face_indices"], region_id)`.

4. **Dry-Run Preview, Then Execute 0-Ngon Auto-Slicing & UV Alignment**
   - Call `tss_api.preview_trim_cuts(obj_name)` first to inspect `planned_cut_segments`, normalized ring cut fractions (`cuts_t`), `resized` panels, and any `ok=False` errors (non-quad/locked/self-intersecting boundaries fail safely without modifying the mesh).
   - If assignment returned `pending=True`, omit `face_indices` (or pass `confirm_pending=True`) when calling `apply_trim_sync(obj_name)` after previewing. Discard a rejected proposal with `cancel_assignment(obj_name)`.
   - Choose `remainder_mode` for regions without preset rules:
     - Use `"FIT_NEAREST"` for frames, borders, beveled panels, or architectural moldings where both ends must close cleanly.
     - Use `"STRICT_CROP"` for continuous bricks, planks, or tiles requiring strict texel density.
   - Call `tss_api.apply_trim_sync(obj_name, remainder_mode=..., repeat_mode=...)`.

5. **Self-Verify & Auto-Repair Loop**
   - Always call `tss_api.check_trim_health(obj_name)` (passing `keep_uv_in_01=False` if you intentionally synced full-span strips outside `[0, 1]`).
   - If `healthy` is `False`, inspect `out_of_bounds`, `degenerate_uv`, `stretch_drift`, `incomplete_fit`, `density_errors`, and `aspect_stretch`, re-run `tss_api.apply_trim_sync(obj_name, face_indices=report["issue_face_indices"])`, and recheck once. Report remaining issues instead of repeating the same repair.

## Hard Safety Constraints
- **Never overwrite Lightmap UV2**: Always pass `uv_layer="UVMap"` (or the project's primary trim UV layer name) when multi-UV meshes are present.
- **Never create N-gons manually**: Rely on `apply_trim_sync` which traces welded quad rings and rejects non-quad, non-manifold, or self-intersecting boundaries cleanly.
- **Reversibility**: If you need to reset geometry before changing layout periods drastically, call `tss_api.clear_autocuts(obj_name)` first.
