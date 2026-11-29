"""Small CE scene fragments; copy only the needed functions into a scene file.

transform_glyphs adapts the glyph mapping in MF-Tools 1.4.10 by John Connell
(copyright 2024, MIT; see licenses/MF-Tools.txt). The remaining functions are
ManiMind examples using native Manim objects, inspired by manim-dsa's examples.
No renderer, dependency installer, backend selection or production state lives here.
"""
from manim import DiGraph, FadeIn, FadeOut, ReplacementTransform, RIGHT, Square, Text, UP, VDict, VGroup


def transform_glyphs(scene, before, after, glyph_map, *, run_time=1.5):
    """Map glyph indices of two single-string MathTex objects, then keep after."""
    source, target = before[0], after[0]
    used_source, used_target, animations = set(), set(), []
    for left, right in glyph_map:
        old = VGroup(*(source[i].copy() if i in used_source else source[i] for i in left))
        new = VGroup(*(target[i] for i in right))
        if left and right:
            animations.append(ReplacementTransform(old, new))
        elif left:
            animations.append(FadeOut(old))
        elif right:
            animations.append(FadeIn(new))
        used_source.update(left)
        used_target.update(right)
    if used_source != set(range(len(source))) or used_target != set(range(len(target))):
        raise ValueError('glyph_map must explicitly cover every source and target glyph')
    scene.play(*animations, run_time=run_time)
    scene.remove(before)
    scene.add(after)
    return after


def indexed_array(values, *, font='Microsoft YaHei'):
    """Return native boxes, values and fixed indices in a VDict."""
    boxes = VGroup(*(Square(side_length=0.8, color='#211F1C', fill_color='#FFFDF4',
                            fill_opacity=1) for _ in values)).arrange(RIGHT, buff=0)
    labels = VGroup(*(Text(str(value), font=font, font_size=32, color='#211F1C').move_to(box)
                      for value, box in zip(values, boxes)))
    indices = VGroup(*(Text(str(i), font=font, font_size=24, color='#211F1C').next_to(box, UP, buff=0.12)
                       for i, box in enumerate(boxes)))
    return VDict({'boxes': boxes, 'values': labels, 'indices': indices})


def swap_array_values(scene, array, left, right, *, run_time=1.0):
    """Animate value exchange without moving the indices; retain the new order."""
    if left == right:
        raise ValueError('choose two different array indices')
    values = array['values']
    first, second = values[left], values[right]
    scene.play(first.animate.move_to(second.get_center()), second.animate.move_to(first.get_center()),
               run_time=run_time)
    values.submobjects[left], values.submobjects[right] = second, first
    return array


def directed_graph(vertices, edges, positions, *, font='Microsoft YaHei'):
    """Build a native DiGraph with caller-supplied geometry and readable labels."""
    return DiGraph(vertices, edges, layout=positions,
                   labels={v: Text(str(v), font=font, font_size=28, color='#211F1C') for v in vertices},
                   vertex_config={'radius': 0.32, 'color': '#211F1C', 'fill_color': '#FFFDF4', 'fill_opacity': 1},
                   edge_config={'stroke_color': '#211F1C'})


def highlight_path(scene, graph, path, *, run_time=0.8):
    """Highlight the supplied path; this does not compute or certify a path."""
    animations = [graph.edges[edge].animate.set_color('#D0453E') for edge in zip(path, path[1:])]
    animations.extend(graph.vertices[v].animate.set_stroke('#D0453E', width=5) for v in path)
    scene.play(*animations, run_time=run_time)
    return graph
