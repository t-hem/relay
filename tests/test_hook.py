from relay.hook import had_activity


def test_had_activity_reads_transcript(tmp_path):
    t = tmp_path / "s.jsonl"
    assert had_activity({}) is None
    assert had_activity({"transcript_path": str(t)}) is False  # never written
    t.write_text("")
    assert had_activity({"transcript_path": str(t)}) is False
    t.write_text('{"type": "user"}\n')
    assert had_activity({"transcript_path": str(t)}) is True
