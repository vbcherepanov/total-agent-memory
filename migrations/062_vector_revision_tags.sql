-- The semantic tier filters the cached candidate pool by tags (excluded tags, see
-- memory_core/vector_search.py VectorScope), but vector_revision_knowledge_update fired only for
-- id, status, project, type and branch. A record that lost or gained an excluded tag in place
-- stayed out of / in the pool until it reloaded for another reason. Recreate the trigger with
-- `tags` in the column list; the body is that of migration 036.
DROP TRIGGER IF EXISTS vector_revision_knowledge_update;
CREATE TRIGGER vector_revision_knowledge_update
AFTER UPDATE OF id, status, project, type, branch, tags ON knowledge BEGIN
    UPDATE vector_index_revision SET revision = revision + 1 WHERE singleton = 1;
    INSERT INTO vector_changes(revision, knowledge_id)
        SELECT revision, OLD.id FROM vector_index_revision WHERE singleton = 1;
    INSERT INTO vector_changes(revision, knowledge_id)
        SELECT revision, NEW.id FROM vector_index_revision WHERE singleton = 1;
    DELETE FROM vector_changes WHERE seq <= (SELECT MAX(seq) FROM vector_changes) - 50000;
END;
