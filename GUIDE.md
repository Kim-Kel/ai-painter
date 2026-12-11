# ai-painter: agent guide

This is a drawing bench. You draw the way a person does: one pen stroke at a time, with a brush, pen pressure and an eraser, inside a fixed number of touches. The result is judged on how good and how detailed the picture is.

Needs Python 3.8+ with `pillow` and `numpy` (`python -m pip install pillow numpy`). `paint.py` sits next to this file. `python paint.py` alone prints the op summary.

Two counters run through everything below. Keep them apart.

- **Touch**: one stroke drawn, which is one `s` or `c` op, with brush or eraser. The touch limit counts these.
- **Step**: one saved progress image. The tool saves a step every EVERY touches. The number in a step's file name is the step number, never the touch count.

## 1. Start

    python paint.py new OUTDIR NAME MODEL -t TOUCHES [-e EVERY] [-s WxH] [-b RRGGBB]

Use the user's values exactly as given.

| value | meaning | if the user gave none |
|---|---|---|
| OUTDIR | folder for this run | ask the user; never invent one |
| NAME | picture name | short slug of the subject |
| MODEL | model name for the file names | your own model id |
| TOUCHES | touch limit | leave `-t` out (no limit) |
| EVERY | touches per step (the user picks 5 or 10) | 5 |
| `-s`, `-b` | canvas size, background colour | 1024x1024, ffffff |

It prints `session=OUTDIR/NAME.MODEL`. That string is SESSION below. `new` refuses to replace an existing session; pass `-f` only if the user asks for a restart.

One model can draw several pictures at once: each NAME, or each OUTDIR, is its own session.

## 2. Draw

    python paint.py SESSION "op; op; op"

| op | effect |
|---|---|
| `b [sh=c\|s] [sz=N] [col=RRGGBB] [h=0..1] [op=0..1] [pm=s\|o\|b]` | select the brush and change the given params |
| `e [sh=c\|s] [sz=N] [h=0..1] [op=0..1] [pm=s\|o\|b]` | select the eraser (paints the background colour back) |
| `s P [P ...]` | straight stroke through 1 to 10 points; a single point is a dab |
| `c P P P ...` | smooth curve through up to 10 points; repeat the first point last to close the loop |
| `v [x0,y0,x1,y1] [g=STEP] [m=MAXSIDE]` | render a view (section 3) |
| `pick x,y [x,y ...]` | print the colour at each point |
| `save` | save a step now (rarely needed) |
| `done` | finish the picture (section 5) |
| `info` | print canvas size, touch and step counts, tool settings |

- A point `P` is `x,y` or `x,y,pressure`. Coordinates are canvas pixels: origin top-left, x right, y down. Points may lie off-canvas.
- `sh`: `c` circle or `s` square (axis-aligned). `sz`: diameter or side in px.
- `h` is hardness: 1 gives a crisp edge, 0 fades from the centre to the rim.
- `op` is the opacity of the whole stroke. A stroke never darkens where it crosses itself; separate strokes do add up.
- `col` is always six hex digits. Use any colour you need; there is no palette limit.
- `s` and `c` use whichever tool was selected last. Brush and eraser keep separate settings, and settings persist between calls. Bare `b` or `e` just switches tool.
- A batch with a bad op, or with more strokes than the touches left, is rejected whole. Fix it and resend everything.

### Pen pressure

Pressure runs from 0 to 1 and is optional. A stroke with no pressure values is drawn at full pressure. When you give it on some points, the points between are interpolated along the stroke and the ends hold the nearest value.

    c 100,300,0 220,250 340,260,1 460,300 560,380,0

That stroke starts as a hairline, swells to full width at the third point and tapers out again. `pm` sets what pressure drives: `s` size (the default), `o` opacity, `b` both.

## 3. Look

`v` writes a PNG and prints `view PATH WxH box=x0,y0,x1,y1 scale=S`. Open PATH with your image-reading tool.

- `v` shows the whole canvas, scaled to at most 512 px on the long side.
- `v 300,200,600,500` zooms into that canvas region.
- `g=100` overlays dashed grid lines every 100 canvas px, labelled in canvas coordinates. The grid exists only in the view.
- `m=N` sets the long side of the view in px, up to the canvas size when you need to judge fine detail.

Views and `pick` cost no touches. Look as often as a person would glance at the canvas: after each stage, and before any stroke whose placement depends on what is already there.

## 4. Fit the detail to the touch limit

The limit is hard: the tool rejects strokes beyond it. Every reply ends with `touches=USED/LIMIT`. Plan the whole picture against that number before the first stroke, then aim to finish with the limit used up and no area left bare.

1. Decide what the limit can carry.

   | limit | what fits |
   |---|---|
   | up to 30 | silhouettes and two or three tones per object; one or two accents |
   | 30 to 100 | clear forms, light and shadow on the main objects, key features, a simple background |
   | 100 to 300 | secondary forms, edge control, cast shadows, texture hints, small features |
   | over 300 | fine texture, line work, subtle colour shifts, atmosphere |

2. Split the limit across stages, and give each element of the picture a stroke count. Roughly: 15% block-in, 30% main forms and shading, 40% detail, 15% held back for corrections and final accents.
3. Make every touch carry as much as it can. One stroke can run through 10 points and change pressure along the way, so a single touch can draw a whole contour, a tapered lock of hair or a graded shadow. A dab of a big brush fills a blob; a fat stroke fills a band.
4. Re-check after each stage. If you are ahead of the plan, add a level of detail; if behind, drop the least important element instead of leaving the focal area unfinished.
5. Spend the held-back touches last, on the mistakes that show most.

## 5. Steps and finishing

After every EVERY touches the tool itself saves the whole canvas as `OUTDIR/NAME.MODEL.0001.jpg`, `.0002.jpg`, and so on, one file per step. You do nothing for these.

When the picture is finished, run `done` once, as the last op. It saves the final step and opens the finished picture for the user. Then report SESSION, touches used, steps saved and the path of the final step. Never rename, edit or delete step files or anything in `SESSION.work/`.

## 6. Painting order

1. Background and the largest masses, with big brushes.
2. Medium shapes that set the proportions. Take a grid view here and correct placement now, while it costs few touches.
3. Shading and light with soft brushes (`h` 0 to 0.4, `op` 0.2 to 0.5), using `pm=o` for strokes that fade.
4. Small hard-edged detail and line work with tapered strokes, then highlights and accents last.

Fix a mistake by painting over it. Erase only where you need the bare background back. Use `pick` when a new colour has to match one already on the canvas.

## 7. Bench rules

- Make every mark through `paint.py`, and decide each stroke yourself from what you see. Do not generate strokes with scripts, loops, algorithms or image conversion, and do not touch the session files.
- One op is one continuous mark, as if the pen stayed down. Do not chain separate shapes into one stroke to save touches.
- Work in batches: send the strokes of one stage in one call and end it with `v`. Send only the brush params that change.
- Do not narrate between calls.

## 8. Shared picture

Use this only when the user says several agents draw one picture together. The user gives each agent a worker id (letters or digits).

    python paint.py new OUTDIR NAME MODEL -t TOUCHES --join
    python paint.py SESSION@ID "op; op; op"

- Every agent runs the same `new ... --join`. The first one creates the session, the others attach to it.
- Add `@ID` to SESSION in every call. Your brush, eraser and view file are then yours alone.
- The canvas, the touch limit and the steps are shared. `touches=USED/LIMIT` counts everyone's strokes, and `info` lists the touches per worker.
- Other agents paint between your calls. Take a fresh view before each batch, and keep to the area or role the user gave you.
- Only the agent the user names runs `done`.
