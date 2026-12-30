from django.test import SimpleTestCase

from infrastructure_monitoring.nvr_health import (
    logical_channel_id,
    parse_hikvision_record_tracks,
)


TRACKS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<TrackList>
  <Track>
    <id>101</id>
    <Channel>101</Channel>
    <Enable>false</Enable>
    <DefaultRecordingMode>CMR</DefaultRecordingMode>
    <TrackSchedule>
      <ScheduleBlockList>
        <ScheduleBlock>
          <ScheduleAction>
            <ScheduleActionStartTime>
              <DayOfWeek>Monday</DayOfWeek>
              <TimeOfDay>00:00:00</TimeOfDay>
            </ScheduleActionStartTime>
            <ScheduleActionEndTime>
              <DayOfWeek>Tuesday</DayOfWeek>
              <TimeOfDay>00:00:00</TimeOfDay>
            </ScheduleActionEndTime>
            <Actions>
              <Record>true</Record>
              <ActionRecordingMode>CMR</ActionRecordingMode>
            </Actions>
          </ScheduleAction>
        </ScheduleBlock>
      </ScheduleBlockList>
    </TrackSchedule>
  </Track>
  <Track>
    <id>201</id>
    <Channel>201</Channel>
    <Enable>true</Enable>
    <DefaultRecordingMode>CMR</DefaultRecordingMode>
  </Track>
</TrackList>
"""


class NvrRecordingParseTests(SimpleTestCase):
    def test_track_channel_maps_to_camera_number(self):
        self.assertEqual(logical_channel_id("101"), "1")
        self.assertEqual(logical_channel_id(1601), "16")
        self.assertEqual(logical_channel_id("4"), "4")

    def test_enabled_track_marks_the_camera_channel(self):
        parsed = parse_hikvision_record_tracks(TRACKS_XML)
        self.assertEqual(parsed["recording_ids"], {"2"})
        self.assertEqual(parsed["enabled"], 1)
        self.assertEqual(len(parsed["schedule"]), 2)
        first = parsed["schedule"][0]
        self.assertEqual(first["channel"], 1)
        self.assertFalse(first["enabled"])
        self.assertEqual(first["days"][0]["day"], "Monday")
        self.assertTrue(first["days"][0]["record"])
