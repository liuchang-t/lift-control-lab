"""Coordinate-reference evidence shared by control, connection and manual paths.

A missing observation is not a lost coordinate. Verification may restore use of
an established reference, but only a successful HOME may establish a new one.
"""
from dataclasses import dataclass
from .registers import REFERENCE_ADDRESSES


@dataclass
class ReferenceState:
    established: bool = False
    pending: bool = False
    reason: str = '尚未建立位置参考'
    revision: int = 0

    @property
    def trusted(self):
        return self.established and not self.pending

    def establish(self):
        self.established = True
        self.pending = False
        self.reason = ''
        self.revision += 1

    def invalidate(self, reason):
        self.established = False
        self.pending = False
        self.reason = str(reason)
        self.revision += 1

    def require_verification(self, reason):
        if self.established:
            self.pending = True
            self.reason = str(reason)
            self.revision += 1

    def verify(self, revision=None):
        # A delayed observation must not overwrite a newer loss event.
        if revision is not None and revision != self.revision:
            return False
        if not self.established:
            return False
        self.pending = False
        self.reason = ''
        return True

    def snapshot(self):
        return dict(established=self.established, pending_verification=self.pending,
                    trusted=self.trusted, reason=self.reason, revision=self.revision)


def reference_write_reason(address, values, known_words=None):
    """Classify explicit writes at send time; ACK loss cannot prove no change.

    Ordinary stop/enable/reset/velocity writes do not alter coordinate evidence.
    Writing an already verified identical coordinate value also keeps it.
    """
    known_words = known_words or {}
    for offset, value in enumerate(values):
        current = address + offset
        if current == 0x0D08 and value == 128:
            return '手动启动回零；本次参考需由完整回零过程重新建立'
        # Official DS2-PR manual PDF p20 (printed p18): P0D-20
        # values 1/2 reset faults AND multi-turn data; unlike P0D-01.
        if current == 0x0D14 and value in (1, 2):
            return '手动复位编码器多圈数据，需重新建立位置参考'
        if current in (0x0B07, 0x0B08):
            return '手动写入位置计数，原坐标参考已改变'
        if current in REFERENCE_ADDRESSES and known_words.get(current) != value:
            return '手动写入坐标相关参数 0x%04X，需重新建立参考' % current
    return ''
