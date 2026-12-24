-- PostgreSQL twin of migrations/062_vector_revision_tags.sql: the revision trigger of knowledge also
-- fires for an in-place change of tags, which the semantic tier's excluded-tag filter reads.
DROP TRIGGER IF EXISTS vector_revision_knowledge_update ON knowledge;
CREATE TRIGGER vector_revision_knowledge_update AFTER UPDATE OF id, status, project, type, branch, tags ON knowledge
    FOR EACH ROW EXECUTE FUNCTION tam_vector_revision_bump();

INSERT INTO migrations (version, description, applied_at)
VALUES ('062', 'vector revision tags', tam_utc_now())
ON CONFLICT(version) DO NOTHING;
