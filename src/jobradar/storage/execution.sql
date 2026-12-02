-- Cross-context/user guard, also protects callers bypassing the Python service.
CREATE TRIGGER IF NOT EXISTS one_active_search_insert BEFORE INSERT ON search_tasks
WHEN NEW.state IN ('pending','running') AND EXISTS (
 SELECT 1 FROM search_tasks t
 JOIN search_contexts c ON c.id=t.context_id JOIN user_profiles p ON p.id=c.profile_id
 JOIN search_contexts own ON own.id=NEW.context_id JOIN user_profiles op ON op.id=own.profile_id
 WHERE t.state IN ('pending','running') AND p.user_id=op.user_id
)
BEGIN SELECT RAISE(ABORT,'SEARCH_ALREADY_RUNNING'); END;
CREATE TRIGGER IF NOT EXISTS one_active_search_update BEFORE UPDATE OF state,context_id ON search_tasks
WHEN NEW.state IN ('pending','running') AND EXISTS (
 SELECT 1 FROM search_tasks t
 JOIN search_contexts c ON c.id=t.context_id JOIN user_profiles p ON p.id=c.profile_id
 JOIN search_contexts own ON own.id=NEW.context_id JOIN user_profiles op ON op.id=own.profile_id
 WHERE t.id!=OLD.id AND t.state IN ('pending','running') AND p.user_id=op.user_id
)
BEGIN SELECT RAISE(ABORT,'SEARCH_ALREADY_RUNNING'); END;
