"""Position-based standstill evidence; speed remains diagnostic feedback."""
SAMPLE_COUNT = 3
SAMPLE_INTERVAL_S = .06
POSITION_SPAN = 20


def position_span(samples):
    values = [sample['position_feedback'] for sample in samples]
    return max(values) - min(values)


def position_stable(samples, config=None):
    count = config.stop_sample_count if config is not None else SAMPLE_COUNT
    span = config.stop_position_span if config is not None else POSITION_SPAN
    return len(samples) >= count and position_span(samples) <= span
