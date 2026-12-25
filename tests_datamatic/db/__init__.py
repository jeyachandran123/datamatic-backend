"""DM-02 PostgreSQL tests. They run only inside a run's test container, on its private
network, against that run's database (``stack db-tests``). Elsewhere they are skipped."""
