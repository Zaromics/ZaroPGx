-- db/init/migrations/08_allow_genotype_array_file_format.sql
-- Applied at app startup by app/api/db_migrations.py. Fresh installs get the same
-- constraint from 00_complete_database_schema.sql.
--
-- genomic_file_headers.file_format gains 'ARRAY': every genotype export that is not a
-- 23andMe or AncestryDNA one (MyHeritage, FamilyTreeDNA, Living DNA, an Illumina
-- report, a PLINK fileset, a plain rsID table) is typed "array", and without this the
-- first such upload would fail header analysis with a CheckViolation, as every gVCF did
-- before 06 and as the two consumer arrays would have before 07. A new file rather
-- than an edit to 07, because a database that already applied 07 never re-runs it.
--
-- VARCHAR(10) still fits: 'ARRAY' is 5 characters.
--
-- Idempotent: the constraint is dropped and re-added.

ALTER TABLE genomic_file_headers DROP CONSTRAINT IF EXISTS genomic_file_headers_file_format_check;

ALTER TABLE genomic_file_headers ADD CONSTRAINT genomic_file_headers_file_format_check CHECK (file_format IN ('BAM','SAM','CRAM','VCF','GVCF','BCF','FASTA','FASTQ','23ANDME','ANCESTRY','ARRAY'));
