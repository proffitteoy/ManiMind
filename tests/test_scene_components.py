"""Native fragments selected from MF-Tools/manim-dsa, without importing plugins."""
import importlib.util
from pathlib import Path

import pytest

manim = pytest.importorskip('manim', reason='requires optional render environment')
spec = importlib.util.spec_from_file_location('scene_components',
    Path(__file__).resolve().parents[1]/'resources/skills/manim/components.py')
components = importlib.util.module_from_spec(spec)
spec.loader.exec_module(components)


@pytest.fixture
def scene(tmp_path):
    with manim.tempconfig({'media_dir':str(tmp_path), 'dry_run':True, 'skip_animations':True}):
        yield manim.Scene()


def test_variable_changes_value_without_moving_name_or_frame(scene):
    variable=components.variable_box('i',0).scale(0.8).shift(manim.RIGHT*2)
    scene.add(variable)
    center=variable['box'].get_center().copy()
    label=variable['label']
    components.set_variable_value(scene,variable,7,run_time=0.1)
    assert variable['value'].text=='7'
    assert variable['box'].get_center()==pytest.approx(center)
    assert variable['value'].get_center()==pytest.approx(center)
    assert variable['label'] is label


def test_stack_push_pop_preserves_lifo_after_scaling_and_moving(scene):
    stack=components.stack([3,7],capacity=3).scale(0.7).shift(manim.RIGHT*2)
    scene.add(stack)
    item=components.push_stack(scene,stack,9,run_time=0.1)
    assert item['value'].text=='9' and len(stack['items'])==3
    assert item['box'].get_stroke_opacity()==1
    assert stack['items'][0]['box'].get_stroke_opacity()==1
    assert item.get_center()==pytest.approx(stack['slots'][2].get_center())
    with pytest.raises(ValueError,match='full'):
        components.push_stack(scene,stack,1)
    popped=components.pop_stack(scene,stack,run_time=0.1)
    assert popped is item and len(stack['items'])==2
    assert stack['items'][-1]['value'].text=='7'
    replacement=components.push_stack(scene,stack,4,run_time=0.1)
    assert replacement.get_center()==pytest.approx(stack['slots'][2].get_center())


def test_empty_stack_rejects_pop(scene):
    with pytest.raises(ValueError,match='empty'):
        components.pop_stack(scene,components.stack(capacity=2))


def test_zero_weight_is_visible_and_label_follows_the_edge(scene):
    graph=components.directed_graph(['A','B'],[('A','B')],{'A':manim.LEFT,'B':manim.RIGHT})
    labels=components.graph_weights(graph,{('A','B'):0})
    label=labels[('A','B')]
    assert label[1].text=='0'
    before=label.get_center().copy()
    graph.shift(manim.UP)
    labels.update()
    assert label.get_center()==pytest.approx(before+manim.UP)


def test_tracker_controls_both_number_and_moved_slider(scene):
    tracker=manim.ValueTracker(0)
    slider=components.tracker_slider(tracker,0,2).shift(manim.RIGHT*3)
    number=components.tracker_number(tracker)
    tracker.set_value(2)
    slider.update();number.update()
    assert number.text=='2.00'
    assert slider['marker'].get_center()==pytest.approx(slider['rail'].get_end())
    tracker.set_value(3)
    slider.update();number.update()
    assert tracker.get_value()==3 and number.text=='3.00'
    assert slider['marker'].get_center()==pytest.approx(slider['rail'].get_end())


def test_cloud_preserves_points_and_builds_a_closed_square_before_filling(scene):
    cloud=components.point_cloud([(0,0),(1,0),(1,1),(0,1)])
    points=list(cloud['points'])
    components.reveal_cloud(scene,cloud,run_time=0.1)
    components.connect_cloud(scene,cloud,threshold=1,run_time=0.1)
    assert len(cloud['edges'])==4
    components.fill_cloud_triangles(scene,cloud,run_time=0.1)
    assert len(cloud['faces'])==0
    components.connect_cloud(scene,cloud,threshold=2**0.5,run_time=0.1)
    components.fill_cloud_triangles(scene,cloud,run_time=0.1)
    assert len(cloud['edges'])==6 and len(cloud['faces'])==4
    assert list(cloud['points'])==points


def test_explicit_edges_are_undirected_and_idempotent(scene):
    cloud=components.point_cloud([(0,0),(1,0),(0,1)])
    components.connect_cloud(scene,cloud,edges=[(1,0),(0,1)],run_time=0.1)
    assert len(cloud['edges'])==1 and (0,1) in cloud['edges'].submob_dict
    components.connect_cloud(scene,cloud,edges=[(0,1)],run_time=0.1)
    assert len(cloud['edges'])==1
    with pytest.raises(ValueError,match='three existing edges'):
        components.fill_cloud_triangles(scene,cloud,[(0,1,2)])
    assert len(cloud['faces'])==0


@pytest.mark.parametrize('points', [[(0,0),(1,0),(2,0)],[(0.1,0.13),(0.2,0.16),(0.3,0.19)]])
def test_collinear_clique_does_not_fake_a_filled_face(scene,points):
    cloud=components.point_cloud(points)
    components.connect_cloud(scene,cloud,threshold=2,run_time=0.1)
    components.fill_cloud_triangles(scene,cloud,run_time=0.1)
    assert len(cloud['faces'])==0
    with pytest.raises(ValueError,match='no drawable triangle'):
        components.fill_cloud_triangles(scene,cloud,[(0,1,2)])


def test_small_coordinates_do_not_discard_a_valid_triangle(scene):
    cloud=components.point_cloud([(0,0),(1e-6,0),(0,1e-6)])
    components.connect_cloud(scene,cloud,threshold=2e-6,run_time=0.1)
    components.fill_cloud_triangles(scene,cloud,run_time=0.1)
    assert len(cloud['edges'])==3 and len(cloud['faces'])==1


def test_continuous_cloud_uses_one_threshold_for_edges_and_faces(scene,monkeypatch):
    cloud=components.point_cloud([(0,0),(1,0),(1,1),(0,1)])
    observed=[];original_play=scene.play
    def play(*animations,**kwargs):
        animation=animations[0]
        if isinstance(animation,manim.UpdateFromAlphaFunc):
            for alpha in (0,0.49,0.5,0.71,1):
                animation.update_function(cloud,alpha)
                observed.append((sum(edge.get_stroke_opacity()>0 for edge in cloud['edges'].submob_dict.values()),
                    sum(face.get_fill_opacity()>0 for face in cloud['faces'].submob_dict.values())))
        return original_play(*animations,**kwargs)
    monkeypatch.setattr(scene,'play',play)
    components.grow_cloud_complex(scene,cloud,2,run_time=0.1)
    assert observed==[(0,0),(0,0),(4,0),(6,4),(6,4)]
    assert cloud['balls'][0].width==pytest.approx(2)
    with pytest.raises(ValueError,match='no existing'):
        components.grow_cloud_complex(scene,cloud,3)


@pytest.mark.parametrize('points', [[(0,0),(0,0)],[(float('nan'),0)],[(0,0,0,0)]])
def test_cloud_rejects_unusable_coordinates(points):
    with pytest.raises(ValueError):
        components.point_cloud(points)


def test_cloud_neighborhoods_follow_current_positions_and_replace_old_circles(scene):
    cloud=components.point_cloud([(0,0),(1,1)]).shift(manim.RIGHT*2)
    balls=components.cloud_neighborhoods(cloud,0.4)
    assert balls[0].get_center()==pytest.approx(cloud['points'][0].get_center())
    assert balls[0].width==pytest.approx(0.8)
    components.cloud_neighborhoods(cloud,0.7)
    assert len(cloud['balls'])==2 and cloud['balls'][0].width==pytest.approx(1.4)
