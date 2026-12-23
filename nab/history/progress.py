"""Which playback position is worth remembering for the file being played."""

from dataclasses import dataclass, field

# Further than playback gets between two position reports, however fast.
_LEAP_SECONDS = 10.0
# A file's last moments. A position in here is "at the end"; playback that has
# moved this far from where a leap landed has carried on from there.
_END_SECONDS = 1.0


@dataclass(slots=True)
class PlaybackProgress:
    """Follows mpv's position reports for one file and says what to save.

    mpv parks on the last frame both when a file has played out and when its
    stream gives out under it (with keep-open it seeks to the end either way),
    so a position at the end is no proof of anything watched. It's believed
    when playback ran into it. After a leap straight there, the place to
    resume from is still wherever the viewer was before.
    """

    start: float = 0.0  # where mpv was asked to begin
    duration: float | None = None
    _reported: float | None = field(default=None, init=False)
    # Set while playback hasn't yet carried on from a leap's landing point.
    _landed: float | None = field(default=None, init=False)
    _before_leap: float | None = field(default=None, init=False)

    def report(self, position: float) -> None:
        """Take in a position mpv just reported."""
        last = self.start if self._reported is None else self._reported
        if position - last > _LEAP_SECONDS:
            if self._landed is None:
                self._before_leap = self._reported
            self._landed = position
        elif self._landed is not None and abs(position - self._landed) > _END_SECONDS:
            self._landed = None
        self._reported = position

    @property
    def position(self) -> float | None:
        """The position to resume from, or None while there's nothing to go on."""
        if self._landed is not None and self._at_end(self._landed):
            return self._before_leap
        return self._reported

    @property
    def played_out(self) -> bool:
        """Whether playback ran into the end of the file, rather than leapt there.

        Asked when mpv says a file is over, which it may do a moment before it
        reports the last position: anything short of a leap from the end counts.
        """
        return (
            self._landed is None
            and self._reported is not None
            and bool(self.duration)
            and self._reported >= self.duration - _LEAP_SECONDS
        )

    def _at_end(self, position: float) -> bool:
        return bool(self.duration) and position >= self.duration - _END_SECONDS
