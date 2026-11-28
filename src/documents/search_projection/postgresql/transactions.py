class CaptureTransactions:
    """Accumulate affected roots alongside Django savepoints until physical commit."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Each frame belongs to a real SQL savepoint. Values indicate that
        # the transaction observed this identity as a live searchable root.
        self.capture_frames = {None: {}}

    def _savepoint(self, sid):
        super()._savepoint(sid)
        self.capture_frames[sid] = {}

    def _savepoint_rollback(self, sid):
        super()._savepoint_rollback(sid)
        self.capture_frames[sid].clear()
        while next(reversed(self.capture_frames)) != sid:
            self.capture_frames.popitem()

    def _savepoint_commit(self, sid):
        super()._savepoint_commit(sid)
        while sid in self.capture_frames:
            _, frame = self.capture_frames.popitem()
            for pk, live in frame.items():
                self.remember(pk, live)

    def remember(self, pk, live):
        frame = self.capture_frames[next(reversed(self.capture_frames))]
        frame[pk] = live or frame.get(pk, False)

    def _commit(self):
        from documents.search_projection.lifecycle import flush

        try:
            flush(self)
            return super()._commit()
        except BaseException:
            # Django's atomic exit only catches DatabaseError from commit.
            # Validation failures must roll back before autocommit is restored.
            super()._rollback()
            raise
        finally:
            self.capture_frames = {None: {}}

    def _rollback(self):
        try:
            return super()._rollback()
        finally:
            self.capture_frames = {None: {}}

    def _close(self):
        self.capture_frames = {None: {}}
        return super()._close()
