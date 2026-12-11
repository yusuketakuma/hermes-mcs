-- 履歴の読取りのための索引。表の中身と追記のみの決まりは変えない。
CREATE INDEX audit_events_kind_entity ON audit_events(kind, entity_id, at);
CREATE INDEX audit_events_at ON audit_events(at);
