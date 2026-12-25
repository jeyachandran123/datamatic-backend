-- FIXTURE (DM-02 vector smoke test). Not a migration and never applied to any schema:
-- a read-only query over inline synthetic rows, run as the runtime role.
-- Query [1,0,0] against C=[1,0,3], A=[2,0,0], B=[1,2,0] with pgvector L2 distance (<->).
-- Expected order A, B, C with distances 1, 2, 3.
WITH items (name, embedding) AS (
    VALUES
        ('C', '[1,0,3]'::vector),
        ('A', '[2,0,0]'::vector),
        ('B', '[1,2,0]'::vector)
)
SELECT name, embedding <-> '[1,0,0]'::vector AS distance
FROM items
ORDER BY distance, name;
