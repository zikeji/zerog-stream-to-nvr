from openpilot.common.transformations.camera import view_frame_from_device_frame
from openpilot.common.transformations.orientation import rot_from_euler


def road_corners(camera, wide_from_device_euler):
  road, wide = camera.narrow_road, camera.wide_road
  wide_from_road = view_frame_from_device_frame @ rot_from_euler(wide_from_device_euler) @ view_frame_from_device_frame.T
  corners = []
  for y in (-0.5, 0.5):
    for x in (-0.5, 0.5):
      ray = wide_from_road @ (x * road.width / road.focal_length, y * road.height / road.focal_length, 1.0)
      corners.append(ray[0] / ray[2] * wide.focal_length / wide.width + 0.5)
      corners.append(ray[1] / ray[2] * wide.focal_length / wide.height + 0.5)
  return " ".join(f"{corner:.5f}" for corner in corners)
