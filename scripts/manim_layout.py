"""Manim CE frame geometry, installed by the host rather than worker source.

This reports independent text boxes. It does not judge mathematical meaning,
contrast, arbitrary shape occlusion, perspective or the user's visual style.
"""
import hashlib
import json
from pathlib import Path


def instrument(scene_class, report_path, source_sha256, canvas):
    from manim import Text, MarkupText, SingleStringMathTex, Rectangle

    original_setup, original_teardown = scene_class.setup, scene_class.tear_down

    def setup(scene):
        original_setup(scene)
        renderer = scene.renderer
        add_frame = renderer.add_frame
        rows, total = [], [0]

        def inspect(frame, num_frames=1):
            if not renderer.skip_animations and num_frames > 0:
                camera = scene.camera
                width, height = camera.frame_width, camera.frame_height
                left, bottom = camera.frame_center[:2] - [width/2, height/2]
                safe_bottom = bottom + height*min(240/canvas[1], 1)
                texts, panels, order = [], [], [0]
                seen = set()

                def visit(mob, locator, group=''):
                    if id(mob) in seen:
                        return
                    seen.add(id(mob))
                    group = mob.__dict__.get('layout_overlap_group', group)
                    order[0] += 1
                    layer=(float(mob.z_index),order[0])
                    if isinstance(mob,Rectangle) and mob.get_fill_opacity()>=.98:
                        panels.append((mob,layer,group))
                    if isinstance(mob, (Text, MarkupText, SingleStringMathTex)):
                        if (mob.width > .01 and mob.height > .01 and
                                any(m.has_points() and m.get_fill_opacity() > .1 for m in mob.get_family())):
                            box = {'left':float(mob.get_left()[0]), 'right':float(mob.get_right()[0]),
                                   'bottom':float(mob.get_bottom()[1]), 'top':float(mob.get_top()[1])}
                            texts.append({'text':getattr(mob, 'text', getattr(mob, 'tex_string', '')),
                                          'selector':locator, 'bbox':box, 'group':group,'layer':layer})
                        return  # MathTex owns its glyphs and subscripts as one object.
                    for index, child in enumerate(mob.submobjects):
                        visit(child, f'{locator}[{index}]', group)
                for index, mob in enumerate(scene.mobjects):
                    visit(mob, f'mobjects[{index}]')
                overlaps, visibility, intentional = [], [], []
                for i, p in enumerate(texts):
                    r = p['bbox']
                    area = (r['right']-r['left'])*(r['top']-r['bottom'])
                    visible = max(0,min(r['right'],left+width)-max(r['left'],left))*max(0,
                        min(r['top'],bottom+height)-max(r['bottom'],safe_bottom))/area
                    if visible < .98:
                        visibility.append({**{k:p[k] for k in ('text','selector','bbox')},
                            'visible_fraction':visible, 'reason':'outside_canvas_or_caption_band'})
                    for panel, layer, group in panels:
                        if layer<=p['layer']:
                            continue
                        if not (panel.get_left()[0]<=r['left']<r['right']<=panel.get_right()[0]
                                and panel.get_bottom()[1]<=r['bottom']<r['top']<=panel.get_top()[1]):
                            continue
                        polygon=[panel.point_from_proportion(t/32)[:2] for t in range(32)]
                        def inside(x,y):
                            crosses=[(b[0]-a[0])*(y-a[1])-(b[1]-a[1])*(x-a[0])
                                     for a,b in zip(polygon,polygon[1:]+polygon[:1])]
                            return min(crosses)>=-1e-6 or max(crosses)<=1e-6
                        if all(inside(x,y) for x in (r['left'],r['right']) for y in (r['bottom'],r['top'])):
                            visibility.append({**{k:p[k] for k in ('text','selector','bbox')},
                                'visible_fraction':0,'reason':'opaque_panel_occlusion'})
                            break
                    for q in texts[i+1:]:
                        s=q['bbox']
                        shared=max(0,min(r['right'],s['right'])-max(r['left'],s['left']))*max(0,
                            min(r['top'],s['top'])-max(r['bottom'],s['bottom']))
                        smaller=min(area,(s['right']-s['left'])*(s['top']-s['bottom']))
                        if shared > smaller*.12:
                            pair={'a':p['text'],'b':q['text'], 'a_selector':p['selector'],
                                'b_selector':q['selector'],'a_bbox':r,'b_bbox':s,'overlap_fraction':shared/smaller}
                            if p['group'] and p['group']==q['group']:
                                intentional.append({**pair,'group':p['group']})
                            else:
                                overlaps.append(pair)
                stamp, fps = float(renderer.time), float(camera.frame_rate)
                # Crossing the blocking threshold must start a new interval.
                signature = json.dumps([[(p['a_selector'],p['b_selector'],p['a'],p['b'],p['overlap_fraction']>.25)
                                         for p in overlaps],
                                        [(p['selector'],p['text'],p['reason']) for p in visibility],
                                        [(p['a_selector'],p['b_selector'],p['group']) for p in intentional]])
                if rows and rows[-1]['signature'] == signature:
                    rows[-1]['end_seconds'] = stamp+(num_frames-1)/fps
                    rows[-1]['frames_scanned'] += num_frames
                else:
                    rows.append({'time_seconds':stamp,'end_seconds':stamp+(num_frames-1)/fps,
                        'frames_scanned':num_frames,'text_overlap_warnings':overlaps,
                        'text_visibility_warnings':visibility,'intentional_text_overlaps':intentional,'signature':signature})
                total[0] += num_frames
            return add_frame(frame, num_frames=num_frames)

        renderer.add_frame = inspect
        scene._manimind_layout = (rows, total)

    def teardown(scene):
        original_teardown(scene)
        rows, total = scene._manimind_layout
        for row in rows:
            row.pop('signature')
        path=Path(report_path)
        path.write_text(json.dumps({'version':1,'source_sha256':source_sha256,
            'duration_seconds':float(scene.renderer.time),'fps':float(scene.camera.frame_rate),
            'layout_samples':rows,'coordinate_space':'manim_camera_world',
            'layout_scope':{'policy_version':1,'frames_scanned':total[0], 'scope':'every_exported_frame',
                'instrumentation_kind':'manim_ce',
                'instrumentation_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                'limitations':__doc__}},ensure_ascii=False,indent=2),encoding='utf-8')

    scene_class.setup, scene_class.tear_down = setup, teardown
