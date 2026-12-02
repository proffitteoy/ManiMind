"""Small CE scene fragments; copy only the needed functions into a scene file.

transform_glyphs adapts the glyph mapping in MF-Tools 1.4.10 by John Connell
(copyright 2024, MIT; see licenses/MF-Tools.txt). Data-structure fragments are
ManiMind examples using native Manim objects, inspired by manim-dsa's examples.
The point-cloud fragments are original project utilities using native CE geometry.
tracker_number follows MF-Tools' DN; tracker_slider follows its VT_Slider motif
with the supplied tracker as the driver. MIT notices for both upstream libraries
are retained in licenses/; exact selection is recorded in SOURCE.json.
No renderer, dependency installer, backend selection or production state lives here.
"""
from itertools import combinations
from math import dist, isfinite

from manim import (BackgroundRectangle, Circle, Create, DiGraph, Dot, FadeIn, FadeOut,
                   LaggedStart, Line, Polygon, Rectangle, ReplacementTransform,
                   RIGHT, Square, Text, UP, UpdateFromAlphaFunc, VDict, VGroup, VMobject, linear)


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


def variable_box(name, value, *, font='Microsoft YaHei'):
    """Native counterpart of manim-dsa MVariable: a named, replaceable value."""
    box = Rectangle(width=1.3, height=0.8, color='#211F1C',
                    fill_color='#FFFDF4', fill_opacity=1)
    number = Text(str(value), font=font, font_size=30, color='#211F1C').move_to(box)
    if number.width > box.width*0.85:
        raise ValueError('value does not fit the variable box')
    label = Text(str(name), font=font, font_size=26, color='#8A6A3A').next_to(box, UP, buff=0.15)
    return VDict({'box': box, 'value': number, 'label': label})


def set_variable_value(scene, variable, value, *, font='Microsoft YaHei', run_time=0.6):
    """Replace the value while preserving the box, name and current scale."""
    number = Text(str(value), font=font, font_size=30, color='#D0453E')
    number.scale(variable['box'].height/0.8).move_to(variable['box'])
    if number.width > variable['box'].width*0.85:
        raise ValueError('value does not fit the variable box')
    scene.play(ReplacementTransform(variable['value'], number), run_time=run_time)
    variable['value'] = number
    scene.remove(number)
    scene.add(variable)
    return variable


def stack(values=(), *, capacity=5, font='Microsoft YaHei'):
    """Native counterpart of MStack; values run bottom-to-top, capacity is fixed."""
    if capacity < 1 or len(values) > capacity:
        raise ValueError('stack capacity must be positive and fit the initial values')
    slots = VGroup(*(Rectangle(width=1.5, height=0.6, stroke_opacity=0, fill_opacity=0)
                     .move_to([0, i*0.72, 0]) for i in range(capacity)))
    container = VMobject(color='#D9A441', stroke_width=4).set_points_as_corners(
        [[-0.95, capacity*0.72, 0], [-0.95, -0.45, 0],
         [0.95, -0.45, 0], [0.95, capacity*0.72, 0]])
    items = VGroup()
    for i, value in enumerate(values):
        box = slots[i].copy().set_stroke('#211F1C', width=2, opacity=1).set_fill('#FFFDF4', opacity=1)
        label = Text(str(value), font=font, font_size=28, color='#211F1C').move_to(box)
        if label.width > box.width*0.85:
            raise ValueError('value does not fit a stack cell')
        items.add(VDict({'box': box, 'value': label}))
    return VDict({'slots': slots, 'container': container, 'items': items}).move_to([0, 0, 0])


def push_stack(scene, stack_, value, *, font='Microsoft YaHei', run_time=0.8):
    """Drop one new cell onto the existing top; moved/scaled stacks remain usable."""
    items, slots = stack_['items'], stack_['slots']
    if len(items) == len(slots):
        raise ValueError('stack is full')
    box = slots[len(items)].copy().set_stroke('#211F1C', width=2, opacity=1).set_fill('#FFFDF4', opacity=1)
    label = Text(str(value), font=font, font_size=28, color='#211F1C')
    label.scale(box.height/0.6).move_to(box)
    if label.width > box.width*0.85:
        raise ValueError('value does not fit a stack cell')
    item = VDict({'box': box, 'value': label})
    destination = item.get_center().copy()
    item.move_to(slots[-1].get_center()+UP*box.height*1.5)
    scene.play(FadeIn(item), run_time=run_time*0.25)
    scene.play(item.animate.move_to(destination), run_time=run_time*0.75)
    scene.remove(item)
    items.add(item)
    return item


def pop_stack(scene, stack_, *, run_time=0.8):
    """Lift and remove the current top; return the removed native cell."""
    items, slots = stack_['items'], stack_['slots']
    if not len(items):
        raise ValueError('stack is empty')
    item = items[-1]
    destination = slots[-1].get_center()+UP*item.height*1.5
    scene.play(item.animate.move_to(destination), run_time=run_time*0.75)
    scene.play(FadeOut(item), run_time=run_time*0.25)
    items.remove(item)
    return item


def graph_weights(graph, weights, *, font='Microsoft YaHei', offset=0.22):
    """Add MGraph-style edge labels, including zero weights; follow moving edges."""
    labels = VDict()
    for edge, weight in weights.items():
        line = graph.edges[edge]
        text = Text(str(weight), font=font, font_size=24, color='#8A6A3A')
        background = BackgroundRectangle(text, fill_color='#FFFDF4', fill_opacity=1, buff=0.06)
        label = VGroup(background, text)

        def position(mob, line=line):
            direction = line.get_unit_vector()
            normal = -direction[1]*RIGHT+direction[0]*UP
            mob.move_to(line.get_center()+offset*normal)

        label.add_updater(position)
        label.update()
        labels[edge] = label
    return labels


def tracker_number(tracker, *, decimal_places=2, font='Microsoft YaHei'):
    """MF-Tools DN with native Text digits: one existing ValueTracker drives it."""
    number = Text(f'{tracker.get_value():.{decimal_places}f}', font=font, font_size=32, color='#211F1C')

    def update(mob):
        value = f'{tracker.get_value():.{decimal_places}f}'
        if mob.text != value:
            replacement = Text(value, font=font, font_size=32, color=mob.get_color())
            replacement.match_height(mob).move_to(mob)
            mob.become(replacement)
            mob.text = value

    number.add_updater(update)
    return number


def tracker_slider(tracker, minimum=0, maximum=1):
    """MF-Tools VT_Slider motif; the caller's tracker drives the movable marker."""
    if maximum <= minimum:
        raise ValueError('slider maximum must be greater than minimum')
    rail = Line([-2, 0, 0], [2, 0, 0], color='#D9A441', stroke_width=12)
    marker = Dot(radius=0.13, color='#D0453E')

    def update(mob):
        fraction = (tracker.get_value()-minimum)/(maximum-minimum)
        mob.move_to(rail.point_from_proportion(min(1, max(0, fraction))))

    marker.add_updater(update)
    marker.update()
    return VDict({'rail': rail, 'marker': marker})


def point_cloud(points, *, radius=0.07, color='#3E63DD'):
    """Build addressable points with empty edge/face/ball groups; preserve order."""
    positions = [tuple(p)+(0,) if len(p) == 2 else tuple(p) for p in points]
    if not isfinite(radius) or radius <= 0:
        raise ValueError('point radius must be finite and positive')
    if any(len(p) != 3 or not all(isfinite(v) for v in p) for p in positions):
        raise ValueError('points must contain finite 2D or 3D coordinates')
    if any(dist(a, b) == 0 for a, b in combinations(positions, 2)):
        raise ValueError('use distinct point positions for a geometric cloud')
    vertices = VGroup(*(Dot(p, radius=radius, color=color).set_z_index(3) for p in positions))
    return VDict({'balls': VGroup(), 'faces': VDict(), 'edges': VDict(), 'points': vertices})


def reveal_cloud(scene, cloud, *, run_time=1.2, lag_ratio=0.12):
    """Reveal the existing points in order; no resampling or replacement."""
    if len(cloud['points']):
        scene.play(LaggedStart(*(FadeIn(point) for point in cloud['points']),
                               lag_ratio=lag_ratio), run_time=run_time)
        scene.add(cloud)
    return cloud


def connect_cloud(scene, cloud, *, threshold=None, edges=None, run_time=1.2):
    """Add explicit undirected edges or all pairs at Euclidean distance <= threshold."""
    if (threshold is None) == (edges is None):
        raise ValueError('provide exactly one of threshold or edges')
    points = cloud['points']
    if threshold is not None:
        if not isfinite(threshold) or threshold < 0:
            raise ValueError('threshold must be finite and nonnegative')
        pairs = [pair for pair in combinations(range(len(points)), 2)
                 if dist(*(points[i].get_center() for i in pair)) <= threshold]
    else:
        pairs = []
        for pair in edges:
            if (len(pair) != 2 or any(type(i) is not int or not 0 <= i < len(points) for i in pair)
                    or pair[0] == pair[1]):
                raise ValueError('edges must contain two distinct valid point indices')
            pairs.append(tuple(sorted(pair)))
    new_edges = {}
    for i, j in dict.fromkeys(pairs):
        if (i, j) not in cloud['edges'].submob_dict:
            new_edges[i, j] = Line(points[i].get_center(), points[j].get_center(),
                                   color='#211F1C', stroke_width=3).set_z_index(2)
    if new_edges:
        scene.play(LaggedStart(*(Create(edge) for edge in new_edges.values()), lag_ratio=0.08),
                   run_time=run_time)
        cloud['edges'].add(new_edges)
        scene.add(cloud)
    return cloud


def fill_cloud_triangles(scene, cloud, triangles=None, *, run_time=1.0):
    """Fill noncollinear 3-cliques in the edges that actually exist, or selected ones."""
    points, edges = cloud['points'], cloud['edges'].submob_dict
    candidates = combinations(range(len(points)), 3) if triangles is None else triangles
    new_faces = {}
    for triple in candidates:
        if (len(triple) != 3 or len(set(triple)) != 3
                or any(type(i) is not int or not 0 <= i < len(points) for i in triple)):
            raise ValueError('triangles must contain three distinct valid point indices')
        triple = tuple(sorted(triple))
        if not all(pair in edges for pair in combinations(triple, 2)):
            if triangles is not None:
                raise ValueError('a triangle requires all three existing edges')
            continue
        if triple in cloud['faces'].submob_dict:
            continue
        a, b, c = (points[i].get_center() for i in triple)
        u, v = b-a, c-a
        cross = (u[1]*v[2]-u[2]*v[1], u[2]*v[0]-u[0]*v[2], u[0]*v[1]-u[1]*v[0])
        if sum(x*x for x in cross) <= 1e-24*sum(x*x for x in u)*sum(x*x for x in v):
            if triangles is not None:
                raise ValueError('collinear points have no drawable triangle area')
            continue
        new_faces[triple] = Polygon(a, b, c, stroke_width=0, fill_color='#0E9F6E',
                                    fill_opacity=0.18).set_z_index(1)
    if new_faces:
        scene.play(LaggedStart(*(FadeIn(face) for face in new_faces.values()), lag_ratio=0.08),
                   run_time=run_time)
        cloud['faces'].add(new_faces)
        scene.add(cloud)
    return cloud


def cloud_neighborhoods(cloud, radius):
    """Replace the current cloud's planar neighborhood circles with the given radius."""
    if not isfinite(radius) or radius <= 0:
        raise ValueError('neighborhood radius must be finite and positive')
    points = [point.get_center() for point in cloud['points']]
    if points and any(abs(p[2]-points[0][2]) > 1e-9 for p in points):
        raise ValueError('neighborhood circles require points in a plane parallel to xy')
    balls = cloud['balls']
    balls.remove(*list(balls))
    balls.add(*(Circle(radius=radius, stroke_color='#E8B93A', stroke_width=1.5,
                       fill_color='#E8B93A', fill_opacity=0.06).move_to(p).set_z_index(0)
                for p in points))
    return balls


def grow_cloud_complex(scene, cloud, max_distance, *, run_time=4.0, show_balls=True):
    """Grow a fresh cloud's Rips 2-skeleton; edges and faces share one distance scale."""
    if not isfinite(max_distance) or max_distance <= 0:
        raise ValueError('maximum distance must be finite and positive')
    if len(cloud['edges']) or len(cloud['faces']) or len(cloud['balls']):
        raise ValueError('continuous growth requires a cloud with no existing edges, faces or balls')
    positions = [point.get_center().copy() for point in cloud['points']]
    if show_balls:
        cloud_neighborhoods(cloud, max_distance/2)
    distances = {(i, j): dist(positions[i], positions[j])
                 for i, j in combinations(range(len(positions)), 2)}
    for pair, length in distances.items():
        if length <= max_distance:
            cloud['edges'][pair] = Line(*(positions[i] for i in pair), color='#211F1C',
                                        stroke_width=3).set_z_index(2)
    face_distances = {}
    for triple in combinations(range(len(positions)), 3):
        if not all(pair in cloud['edges'].submob_dict for pair in combinations(triple, 2)):
            continue
        a, b, c = (positions[i] for i in triple)
        u, v = b-a, c-a
        cross = (u[1]*v[2]-u[2]*v[1], u[2]*v[0]-u[0]*v[2], u[0]*v[1]-u[1]*v[0])
        if sum(x*x for x in cross) > 1e-24*sum(x*x for x in u)*sum(x*x for x in v):
            cloud['faces'][triple] = Polygon(a, b, c, stroke_width=0, fill_color='#0E9F6E',
                                             fill_opacity=0.18).set_z_index(1)
            face_distances[triple] = max(distances[pair] for pair in combinations(triple, 2))

    def update(group, alpha):
        distance = max_distance*alpha
        for ball in group['balls']:
            ball.scale_to_fit_width(max(distance, 1e-6))
            ball.set_stroke(opacity=1 if distance > 0 else 0)
            ball.set_fill(opacity=0.06 if distance > 0 else 0)
        for pair, edge in group['edges'].submob_dict.items():
            edge.set_stroke(opacity=1 if distances[pair] <= distance else 0)
        for triple, face in group['faces'].submob_dict.items():
            face.set_fill(opacity=0.18 if face_distances[triple] <= distance else 0)

    update(cloud, 0)
    scene.add(cloud)
    scene.play(UpdateFromAlphaFunc(cloud, update), run_time=run_time, rate_func=linear)
    return cloud
