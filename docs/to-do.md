---
title: Project To‑Do & Roadmap
curated: true
---

# Project To‑Do & Roadmap

## Input Format Support Priorities

- **Priority 0   (Supported)**: VCF, GRCh38, NGS-derived
- **Priority 1   (Supported)**: VCF, GRCh37, NGS-derived — lifted over to GRCh38
  automatically before analysis (GATK Picard `LiftoverVcf` in gatk-api, UCSC hg19→hg38
  chain). Unliftable variants are dropped and counted; an implausibly high reject rate
  fails the run instead of producing a near-empty result.
- **Priority 2   (Testing)**: BAM, CRAM, SAM, BCF, gVCF (NGS-derived; GRCh38, except that a
  GRCh37 BCF is converted and then lifted over like a VCF, and a GRCh37 gVCF is genotyped
  at PharmCAT's positions expressed in GRCh37 and then lifted). A GRCh38 gVCF
  is genotyped into a plain VCF by gatk-api's `/gvcf-to-vcf` (two `GenotypeGVCFs` passes,
  the first `--include-non-variant-sites` over `pharmcat_positions.vcf`) before analysis.
  A gVCF whose reference blocks are written `<*>` rather than GATK's `<NON_REF>`
  (DeepVariant's spelling, per its own gVCF documentation) takes the same lane: the
  allele is renamed while the file is staged, because `GenotypeGVCFs` reads GATK's
  spelling only. MEASURED (GATK 4.7.0.0, synthetic GRCh38 gVCF over PharmCAT's 1,226
  positions): renamed, it genotypes clean in 2.3 s — 1,362 rows, 1,361 reference calls
  under the lane's own thresholds and the one variant the file carried, no symbolic
  allele left in the output. Un-renamed it does not refuse the input but writes 115 rows
  and then dies on "The list of input alleles must contain <NON_REF>", which is why the
  rename pass also audits every record and refuses at the door instead.
  `bcftools convert --gvcf2vcf` is NOT the alternative: measured on a GATK file it keeps
  `<NON_REF>`, and on a `<*>` file it keeps `<*>` on all 86,227 rows it writes from
  1,225 blocks (one per base). [DONE Dec 2026, fix/gvcf-keeps-deepvariant-calls]
  DeepVariant 1.10's public HG003 WGS gVCF has been through the lane. It lost 13 of
  DeepVariant's 21 calls at PharmCAT's positions and 59% genome-wide to GATK's QUAL bar,
  which DeepVariant's calibrated likelihoods fall under; a `<*>` gVCF is now judged on
  GQ alone and agrees with the same run's VCF on every gene both call.
- **Not accepted**: a gVCF whose reference blocks carry NO alternate allele — ALT `.`
  with the extent in INFO `END`. MEASURED (bcftools 1.24, `bcftools mpileup -a FORMAT/DP
  | bcftools call -m -g 10`) as what **bcftools** writes: `bcftools call -g` does **not**
  write `<*>`.
  `chr10 94762900 . A . . . END=94762974;MIN_DP=30 GT:DP 0/0:30`. Renaming has no allele
  to rename and the blocks carry no non-reference likelihood (`GT:DP`, no `PL`), so
  GenotypeGVCFs has nothing to genotype. **These are detected and refused at upload.**
  Supporting them is a real option and a separate lane — expand the blocks over `pharmcat_positions.vcf`
  without GATK (`bcftools convert --gvcf2vcf` + `bcftools view -T positions -a` yields
  exactly the 1,226 rows, measured) — but the genotypes would then be the caller's own
  rather than re-derived, so the provenance paragraph needs its own wording.
  Also not accepted: a gVCF carrying nothing identifiable in the records read.
- **FASTQ** (in testing): short-read, single- or paired-end, up to 20 GB. Aligned to GRCh38
  with the bwa-mem GATK already bundles, then analyzed as a BAM. Refused: over the cap
  (`FASTQ_MAX_UPLOAD_BYTES`, 20 GB by default), more than the free disk can hold (about 9x
  the FASTQ, checked before alignment starts), long reads (ONT, PacBio), or a platform that
  cannot be read from the read names. The cap is about scratch disk and run time. On 2% of
  NA12878's 30x reads (1.08 GB, 7.6 M pairs) alignment took 11 minutes and peaked at 6.1x
  the FASTQ's size in disk (Oct 2026), so a whole genome would take hours.
  **Alignment does not fit the minimum host (Dec 2026).** NA12878 NextSeq (ENA
  SRR6061292: 17.4 M pairs, 3.4 GB, about 1.3x), BwaSpark with the shipped arguments
  under 4 CPUs and 16 GB without swap: killed out of memory at task 102 of 109, after 56
  minutes. Memory holds at 6-7 GB for most of the run and climbs to the cap in the last
  third; with 20 CPUs and 8 MB partitions it also ran out, at 91%, so neither fewer
  threads nor smaller partitions bound it. On 2 M pairs it peaked at 13 GB (8.3 GB with
  8 MB partitions). **Plain `bwa mem` fits:** on the same input and cap, `bwa mem -t 4`
  completed in 72 minutes and peaked at 8.3 GB, flat at 5.6-6.3 GB for most of the run.
  It needs its own index (5.4 GB; 57 minutes to build on one CPU, under 8 GB).
  **Decided 2026-12-19: bwa mem is the default, BwaSpark a setting (`ALIGN_ENGINE`),
  #367.** End to end on the same input under 4 CPUs and 16 GB: 62 minutes, 6.0 GB peak
  process memory, about 12 GB of scratch disk at the peak, report complete. Getting
  there took two changes to the first cut: sort runs after bwa rather than beside it
  (15.2 GB as one pipe), and bwa's batch is 10 M bases, not GATK's 100 M (12.9 GB
  against 5.9 GB, same time, same calls). On the NA12878 30x pharmacogene panel
  (898,855 pairs) its calls are identical to BwaSpark's, PharmCAT's 22 genes and PyPGx's
  87.
- **Consumer genotyping arrays (SHIPPED in 0.4.3)**: 23andMe and AncestryDNA raw-data
  exports, read onto PharmCAT's own GRCh38 positions **by rs identifier** rather than by
  coordinate — a coordinate-keyed conversion silently drops `rs6025` (Factor V Leiden),
  where the two builds disagree about which allele is the reference.

  The problem it named is solved by the AMP/CAP Tier 1 gate rather than by the conversion:
  a gene whose minimum allele set the file cannot assess is reported as not called, naming
  the alleles that were missed, instead of printing a reference call built from positions
  nobody read. PyPGx does not run at all (it calls copy number from read depth; an array
  has no reads).

  Measured: a chip-shaped file carrying **every** rs-identified position yields 20
  called genes, so the ceiling on a real export is the vendor's marker selection. Both vendor layouts were put through the lane on the shipped
  image and produce **identical** output — AncestryDNA's two allele columns are the trap
  (`bcftools convert --tsv2vcf` reads only the first and invents an `N`). See
  `docs/user/file-formats.md`.
- **Not accepted yet — support in development**: T2T-CHM13, in any format. Detected from
  the file's own contig lengths or `##reference=` line and refused for now. A liftover
  lane for it has to solve two problems: the T2T chains exclude GRCh38's ALT contigs
  (GSTT1 lives on one), and CYP2D6's CHM13 representation is uncharacterised.
- **Not accepted — long reads**: ONT and PacBio, in FASTQ (detected from the read
  names) and refused. Accepting them is a lane, not a flag: bwa-mem has no long-read
  preset, so alignment needs minimap2, and OptiType types HLA from short reads only.
  PyPGx has a long-read mode with no structural-variant detection; pangu
  (BSD-3-Clause-Clear) calls CYP2D6 from PacBio HiFi. See
  `scripts/getrm/caller-augmentation.md`.
- **Priority 3   (Research)**: Other sequencing/genotyping formats
- **Priority 4   (Research)**: BED, TXT formats

## Pipeline Function

- [DONE Aug 2026] Real coordinate-conversion liftover for GRCh37 input: Picard
  `LiftoverVcf` (bundled in GATK, `/liftover-vcf` on gatk-api) with UCSC's
  hg19ToHg38.over.chain.gz, contig-prefix normalisation in front of it, a reject VCF with
  per-record reasons, and a reject-rate guard. Plain `bcftools annotate --rename-chrs` was
  tried and deleted earlier (Aug 2026) because it only renames contigs, it does not
  convert coordinates. Both report lanes state the per-run counts ("N variants lifted,
  N dropped as unliftable"), read from the liftover step's output_data.
- Clarify workflow vs job IDs; define single source for workflow definition and per-run job state
- Represent workflows as finite state matrix, each unique and deterministic workflow should have an assigned ID which can be quickly spot checked 
- Nextflow orchestration
  - Dynamic resource allocation (CPU/memory by attempt, file type+size): moot as framed.
    Every Nextflow process is a curl call to a service, so the services' compose limits
    hold the resources; per-process cpus/memory were removed (968ec89, Oct 2026) and
    `tests/test_nextflow_config_resources.py` keeps them out.
  - [DONE, by the app rather than Nextflow] Track the active step in the page: each
    service reports its step (`app/utils/job_client.py`), the page lights the running
    stage's glyph, and the bar is weighted by step (below).
- [DONE Oct 2026, fix/progress-bar-weighted-steps] Progress is a weighted sum of the
  steps a job runs, each weighted by its measured duration and paced by how long it has
  been running, so it reaches 100% across any input type; it used to freeze for minutes
  when steps ran in parallel.
- Accept uploads by URL (streamed). The upload takes files only.
- [DONE Nov 2026, feat/use-uploaded-bam-index] A BAM's index uploaded with it is used:
  saved beside the upload, where every step that reads the BAM is handed it, once it has
  been read against the data (`bam_index_mismatch` in `app/api/utils/file_utils.py`; 0.6 s
  on NA12878's 30x BAM). An index of another file, or of an earlier version of the same
  one under the same name, would send htslib to offsets that are not this file's, so one
  that fails the check is dropped with a warning naming why. Other formats' indexes are
  still named and not used: a CRAM, SAM or FASTQ becomes a BAM gatk-api indexes, and a
  VCF is indexed in moments.
- [DONE Oct 2026] Index files: a current index beside an alignment is reused, otherwise the
  service indexes it (`app/utils/shared_input.py`). Unaligned reads (FASTQ) are aligned to
  GRCh38's main contigs plus chr22_KI270879v1_alt, cut from the hg38 FASTA the genome
  downloader stages (UCSC's hg38, `reference/GRCh38/ucsc/hg38.fasta`;
  `scripts/build-align-index.sh`).
- [DONE Sep-Oct 2026] Preprocessing beside PyPGx's VCF: for aligned reads and gVCFs, ZaroPGx
  genotypes every PharmCAT position itself (1f4d8a2); reads on GRCh38's ALT contigs are
  aligned again to the main contigs (below).
- [DONE] Add mtdna-server-2: mutserve, haplogrep3 and haplocheck in the `mtdna` sidecar,
  supplying the MT-RNR1 outside call and the report's mtDNA section.
- [DONE Oct 2026] ZaroHLA (OptiType) is wired in: the `hla_typing` step types HLA-A, -B and
  -C from every alignment input, and HLA-A and -B reach PharmCAT as outside calls.
- Improve analysis, make better use of samtools and bcftools
- [DONE Oct 2026, fix/discard-uploads-when-job-ends] A job's upload is deleted when the
  job completes, fails or is cancelled (`KEEP_UPLOADS=true` keeps it); it used to stay
  for good, 41 GB per 30x genome. The mtDNA sidecar's `data/temp/mtdna/<job_id>/`, left
  behind by a worker killed mid-request, is now in the completion cleanup.
- [DONE Oct 2026, fix/sidecar-work-dirs-per-job] Sidecars work in
  `data/temp/<service>/<job_id>/`, removed when the job ends however it ends; PyPGx's
  /genotype no longer copies its pipelines and a summary JSON into the patient's report
  root.
- [DONE Oct 2026, fix/pypgx-full-record] PyPGx's per-gene evidence reaches the report.
  The dormant merge (it read pipeline folders that never reach the job directory, with
  column names results.zip does not have) is deleted; the wrapper now reads PyPGx's
  whole record (phenotype where PyPGx has a rule, copy number, candidate alleles,
  alternative phasings, supporting variants with allele fractions) and keeps the
  copy-number and allele-fraction plots. PyPGx does not fill gaps in PharmCAT's rows:
  PharmCAT stays the source of the phenotype for every gene it covers, and PyPGx's
  calls reach it as diplotype-only outside calls.

- [DONE Oct 2026, feat/realign-alt-loci] Reads on GRCh38's ALT contigs. An alignment
  made against a GRCh38 that has them (NCBI's full GRCh38, for one) without ALT-awareness
  puts many CYP2D6 and UGT2B17/UGT2B15 reads there as their primary alignment (on
  NA12878, 529 of CYP2D6's 1,570 stayed on chr22), where PyPGx never reads. ALT-aware,
  BWA keeps a read with a hit on the main chromosomes there and writes its ALT hit as a
  supplementary copy; only a read with no such hit is primary on the ALT (1 in
  NA12878's BAM).
  On NA12878 aligned so, CYP2D6 came out *1/*1 (truth *3/*68+*4) with no flag, at 48%
  MAPQ 0. Those loci's reads are now aligned again to the main contigs (gatk-api
  /realign-reads, BwaSpark) before PyPGx and PharmCAT's positions read them; the 66
  PyPGx calls then match the published ALT-aware BAM's. Needs the alignment index;
  without it the genes are flagged with the reason.

## Calling & Tools

### PharmCAT
  - Implement translation layer (lexicon) to translate outside calls to recognized
    nomenclature. In part: `app/utils/allele_translate.py` rewrites the synonym genes
    (ABCG2, IFNL3, VKORC1) and CYP2D6's tandem spelling; other genes pass through.
  - [DONE] Assume reference when missing: the upload page's two options (defaults from
    `.env`) for VCF and BCF; forced off for alignments and gVCFs, where ZaroPGx genotypes
    every PharmCAT position itself.
  - [DONE] Genes PharmCAT calls but cannot name. PharmCAT 3.4 has no NUDT15 *2, so
    every *2 carrier came back *3 — *2/*2 as *3/*3, *2/*5 as *3/*5. PyPGx names *2, and
    had NUDT15 right 10 times of 11 on the GeT-RM genomes against PharmCAT's 8,
    including every case PharmCAT had right. `fix/nudt15-prefer-pypgx` hands PyPGx's
    call over as an outside call.
    The branch was held for a while because PharmCAT has no *2 anywhere — not in
    `NUDT15_translation.json`, not in its CPIC function data — so an outside call
    naming *2 is accepted and then given `Unassigned function`: the phenotype came out
    `n/a` and no CPIC thiopurine recommendation matched.
    **Resolved by reading the definitions rather than choosing a label.** PyPGx's *2 is
    `13-48037782-A-AGGAGTC` + `13-48045719-C-T`; PharmCAT's *3 is
    `48037782 "AGGAGTC or AGGAGTCGGAGTC"` **and** `48045719 "T"`, which permits either
    state of the 6 bp duplication. The haplotype PyPGx calls *2 is therefore one
    PharmCAT's own definition calls *3, so translating it is a rename into PharmCAT's
    nomenclature, not an approximation. NUDT15 joined `SYNONYM_GENES` in
    `app/utils/allele_translate.py` and `lexicon/allele_map_pypgx_to_pharmcat.json`
    maps *2 to *3; `outside.tsv` already passes through `translate_outside_tsv_file`.
    Verified against the shipped 0.4.1 image: *2/*5 becomes *3/*5, and PharmCAT's own
    phenotype table (253 diplotypes) gives *3/*5 and *3/*3 Poor Metabolizer. PyPGx's
    *2 is still shown in the PyPGx evidence panel, so the specific name is not lost.
    Before adding any gene to a preference list, check that PyPGx's allele names for it
    are a subset of PharmCAT's, or that the ones that are not can be translated this way.
  - CYP4F2 is the other gene PyPGx scored better on, 18 of 20 against 17, with no case
    PharmCAT alone had right. One call is thin; held until more samples than GeT-RM's say
    the same. `scripts/getrm/caller-augmentation.md` has the per-gene table.
  - [DONE Oct 2026] Say on the call when the two callers disagree about a gene both of
    them call (`app/reports/caller_agreement.py`). PharmCAT's was printed and PyPGx's
    dropped, with nothing marking the difference: in NA19908 PharmCAT printed CYP4F2
    `*1/*4` while PyPGx called `*2/*3`, which is what GeT-RM says. A difference in the
    alleles is now a note beside the call, a note in the Executive Summary and one
    alert; which call is printed does not change. Only star-allele calls are compared,
    and NAT2 is left out because its two callers use different names — 14 notes over the
    61 GeT-RM genomes, never more than one in a report.
### PyPGx
  - Batch execution (done) and advanced parallelization controls (CPU/RAM/storage)
  - BAM-to-VCF preprocessing check
  - Evaluate imputation options; expose via advanced settings
  - CYP2D6 structural calls. PyPGx calls `*5` well — right in six of the seven
    GeT-RM genomes carrying one, and right on tandems like `*1/*36x2 + *10`. Both
    structural misses have the total copy number right, so no depth check reaches
    either, and they are different errors. `*5/*36x2+*10x2` as
    `*36 + *10/*36 + *10` (CNV state `Tandem2B`) is the same four copies split two and
    two instead of none and four: a limit of the CNV-state vocabulary, which the
    published CYP2D6 leaders resolve from CYP2D7 breakpoints or long reads.
    `*10/*36x2` as `*10/*36 + *10` (`Tandem2A`) has the second `*36` read as `*10`, and
    short reads settle it: [DONE Dec 2026, fix/cyp2d6-hybrid-copies-are-counted]
    `scripts/getrm/exon9_share.py` counts the copies with CYP2D7's exon 9 (0.205 measured
    from 176 reads for NA18565, 0.20 predicted by GeT-RM's call, 0.40 by ours).
    Correcting PyPGx's call from that count is not started and is worth little: every
    CYP2D6 miss is Intermediate Metabolizer either way, with the same CPIC and DPWG
    guidance. See `scripts/getrm/caller-augmentation.md`.
  - Read-backed phasing for CYP2D6, which the reads support; not for CYP4F2, which they
    do not. **Built 2026-10-27** on `feat/read-phase-adjudication`: the pypgx lane
    counts the fragments carrying each pair of heterozygous defining variants within
    1 kb (`docker/pypgx/read_phase.py`, `/read-phase`, published as `read_phase.json`)
    and the report says where the reads contradict the arrangement a printed call
    asserts (`app/reports/read_phase.py`): a note beside the call, one in the Executive
    Summary, one alert. The call is printed unchanged — naming the right allele from a
    corrected arrangement needs the allele definition table, which is the follow-up.
    The built code reproduces the measurement on all 61 genomes (719 pairs, 415 the
    reads decide against mpileup's 413 — it reads deletions mpileup drops — 413
    agreeing, the same two contradictions). What follows is what was measured before it
    was built. Phasing is Beagle's today: statistical, from a reference panel, with no
    read evidence behind it, and two wrong calls are phasing errors. Measured on the cached
    cuts (`scripts/getrm/phase-blocks.py`): CYP4F2's two `*4` variants are 17,957 bp
    apart, and although 55 heterozygous sites lie between them the 2x150 reads leave
    gaps no fragment bridges — 6 in HG00436, the widest 3,485 bp, 8 in NA19908 — so the
    two fall in different read-backed phase blocks in both, and no short-read phaser can
    decide `*4` against `*2/*3`. CYP2D6 is the opposite: in HG00589, called `*2/*21`
    where GeT-RM says `*1/*21`, all three deciding positions are heterozygous and in one
    block, and the pair that settles it (2850C>T and `*21`'s insertion, 270 bp apart) is
    carried by 7 fragments that all put the two **together**, none apart — which makes
    the call GeT-RM's `*1/*21`. Adjudicate, do not re-phase, and **check every call, not
    the ones PyPGx flags**: keying the check to `alternative_phase` finds nothing (the
    reads decide 3 of its 34 cases and confirm all three), and HG00589 carries
    `alternative_phase: null` — Beagle was confident and wrong. Measured with
    `scripts/getrm/arrangement.py` over all 61 genomes: 719 pairs within
    1 kb, 413 the reads decide, 411 agreeing with the call. The yield is one corrected CYP2D6 call plus a
    CYP2F1 call with no dosing guideline, so the case is cheapness and safety, not
    volume. It must read indels (HG00589's `*21` is an insertion) and must not treat two
    variants at one position as a phasing question (UGT1A1 `*28` and `*36` are competing
    alleles of one repeat, and conflating them invents contradictions).
    `scripts/getrm/phasing.md` has the measurements.
    Only 51 of the 179 star alleles defined by two or more core variants have their
    whole span inside one 2x150 fragment, so reads reach about 28% of the alleles where
    phase decides anything (median span 2,422 bp, 90th percentile 24,242 bp), and
    chaining through intervening heterozygous sites does not rescue the rest. What they
    do reach is concentrated in PyPGx's genes — CYP2D6 15 of 49, CYP2A6 9 of 12,
    UGT1A1 2 of 2 — not PharmCAT's, whose one plausibly reachable unresolved call
    (CYP2B6 `*1/*6 or *1/*9`, 2,422 bp) is not reachable. PyPGx already names the
    alternative reading on the 34 calls over 61 genomes that hang on phase
    (`alternative_phase`), and deciding between two arrangements of two variants needs
    no phaser: count the fragments covering both, as `scripts/getrm/phase-blocks.py`
    does. Settled outright in the cuts: APOE rs429358/rs7412 138 bp apart, 9 fragments;
    CYP1B1's `*2` pair 213 bp, 16; CYP2D6's 2850C>T and `*21` insertion 270 bp, 8.
    Report the read evidence beside the call first, as the caller-disagreement note
    does, and only decide the call once the agreement rate is measured. Upstream will
    not do it for us: PyPGx has accepted a *fully* phased VCF since 0.10.0 (issue #32)
    and every phasing change since is a Beagle bug fix, with no mention of read-backed
    phasing; PharmCAT reads `FORMAT/PS` from 3.0 but its phase-sensitive genes are the
    wide ones.
  - The same question for the calls **PharmCAT** makes, which the read-phase lane
    deliberately says nothing about (its docstring: "for a gene the report prints
    PharmCAT's call for, PyPGx's arrangement is not the printed one").
    **Built 2026-11-10** on `feat/pharmcat-phase-check`. PharmCAT reads an unphased file,
    so where a gene has two or more heterozygous defining positions it reports the
    diplotype its allele definitions explain most specifically: `effectivelyPhased` is
    false on 169 of the 1,159 calls its matcher made over the 61 genomes. The allele
    definition table this needed is in PharmCAT's own jar, so
    `docker/pharmcat/definitions.py` publishes the part that answers the question —
    positions, each allele's required bases and score, each diplotype's phenotype — as a
    419 kB gzipped digest beside the run data, written at startup and **not committed**,
    because the definitions are ClinPGx's (CC-BY-SA-4.0). `app/reports/pharmcat_phase.py`
    reads it at report time, so an older run re-rendered gains the note, as with
    `rarity.py`. Naming a chromosome took three rules the runs taught: a definition can
    ask for an IUPAC code (CYP2C19 `*2` wants `R` at chr10:94775507); a position with no
    call neither fits nor fails (NUDT15 `*5` in HG00277); and an allele's score is how
    many of its specified positions were read and match — which is PharmCAT's own
    `matchScore`, agreeing on 1,055 of the 1,078 calls this reproduces. Reproducing the
    printed call as the best-scoring arrangement is the license to name the other one:
    1,078 of 1,132 two-allele calls (95.2%), and the other 54 say nothing.
    **PharmCAT raises its own `ambiguity` message for 68 of the 82 it could otherwise
    name** ("The assigned genotype is `*1/*6`; however, `*4/*9` cannot be ruled out"),
    so this speaks for the other 14 —
    0.23 per report, NAT2 5, SLCO1B1 2, NUDT15 2, TPMT 2, UGT1A1 2, G6PD 1 — 7 of them a
    different phenotype. **PharmCAT's own sentence moved up beside the call with it**
    (`place_warnings`), out of the list of PharmCAT's notes under the gene table where it
    used to print: a reader who learned to look beside the call read the 68 as
    unqualified. One slot, two possible authors, never both — PharmCAT's text unabridged
    and under its name (68 of 68 placed over the 61 genomes; each is 87–110 characters,
    1.11 per run, and every one names the diplotype its row shows, which is the condition
    for placing it). The Methodology paragraph says "in its own words beside the call"
    only where every one of them reached a row. NA18526's NUDT15 `*1/*3` (Intermediate Metabolizer) reads just
    as well as `*3/*6` (Poor Metabolizer), 7,937 bp apart, and nothing in the report said
    so.
  - [DONE Dec 2026, feat/pharmcat-read-phase-verdict] The reads' answer for the calls
    PharmCAT makes. Where `read_phase.json` decided a pair made of two of a call's
    heterozygous positions, the report says beside the call whether the reads agree with
    the printed pairing or contradict it, after PharmCAT's own ambiguity note where it
    wrote one (`app/reports/pharmcat_phase.py`). The printed call does not change.
    NA12878's UGT1A1 `*1/*80+*28` is one: PharmCAT says `*28/*80` cannot be ruled out,
    and 6 fragments to 1 put *80 and *28 together. A contradiction is also alerted and
    marked on the Executive Summary. Still open:
    - [ANSWERED Dec 2026: no] Counting PharmCAT's panel too. The lane counts PyPGx's
      `GRCh38Core` positions, 746 of PharmCAT's 1,235, but over the 61 GeT-RM reports
      the reads could at best settle 39 of 99 open pairings with PharmCAT's positions
      and 38 without: one NAT2 call, not worth a pypgx image rebuild.
    - No answer for calls PharmCAT prints as "A or B", for DPYD and RYR1, or for a
      printed call its definitions do not score highest (NA12878's NAT2 `*4/*5`).
    - How often it speaks is unmeasured: the 61 GeT-RM runs were VCF inputs. Positions
      alone bound it at 38 of their 99 open pairings.
  - [DONE Nov 2026, fix/bam-upload-index] The read-phase check never ran on a BAM
    upload: it builds no index, and nothing indexed a BAM uploaded alone where it is
    read (each step indexed its own link to it), so every BAM report said nothing about
    phase, `read_phase.json` reading `not_run: the alignment has no index beside it`.
    The app now indexes a BAM once beside the upload in header analysis (134 s on
    NA12878's 30x BAM), and every step is handed that index: on the same BAM the check
    ran (29 pairs, 11 decided), and PyPGx, ZaroHLA and mtDNA no longer index it
    themselves.
  - [DONE Oct 2026] `GeneConfig.get_gene_set()` answered a name it did not know with
    *every* gene (`docker/pypgx/pypgx_wrapper.py`). Reachable without a typo:
    `_get_fallback_config()`, used when `config/genes.json` is not mounted, defines
    only `all` and `core`, so `pharmcat_outside_call_genes` asked for
    `pharmcat_can_call`, received all 91 genes, found every gene to be PharmCAT's own
    and handed PharmCAT no outside call at all — CYP2D6 included — in a run that
    otherwise looked normal. It now raises, naming the file and the sets it has, and a
    test checks that every set the wrapper names is in `genes.json`. Sets and
    categories were confused too: `/genotype` tested a requested name against the
    *categories*, so `genes=phase2` genotyped all 91 instead of its 8 and
    `genes=neuropsychopharmacogenes` was refused as an unsupported gene; a new
    `resolve_gene_selection()` takes a set, else a category, else a 400. Found while
    adding `pypgx_preferred_genes`, which reads `load_config()` directly.
  - [DONE Dec 2026] CYP2D6 and CYP2A6 have no second caller in the stack, so their seven
    wrong calls on GeT-RM went unchallenged. A PyPGx call of either now carries "Single
    caller (PyPGx); not independently confirmed" beside it, and one informational alert
    states the limitation: no second caller or orthogonal method, and, where copy number
    was measured, the limited accuracy of short-read structural-variant calling
    (`app/reports/single_caller.py`). A second caller that could actually disagree, such
    as StellarPGx run as a disagreement detector, is still open.
### HLA Typing
  - [DONE Sep 2026] ZaroHLA types HLA-A/B/C from the aligned BAM on every alignment lane, a
    FASTQ after its alignment to GRCh38; the raw-FASTQ OptiType route was removed (3f53a38).
### Ancillary and Future tools
  - Now included in Zaromics suite
  - Star-allele callers surveyed Oct 2026, measured against where ZaroPGx actually loses
    calls rather than against their published figures:
    `scripts/getrm/caller-augmentation.md`. Cyrius (PolyForm Strict 1.0.0, which forbids
    distributing or modifying it) and Aldy (Indiana University, noncommercial, no
    third-party data processing) cannot go in the images we publish — a distribution
    limit, not a commercial one. ursaPGx is MIT but hands CYP2D6 to Cyrius and scores
    below us on everything else. StellarPGx was measured and not adopted
    (`scripts/getrm/stellarpgx-comparison.md`).
  - Cyrius as an opt-in CYP2D6 second opinion the operator installs themselves — measured
    Oct 2026 on **all 31 GeT-RM genomes with a scored CYP2D6 call**, and **not worth
    taking on**. It scores 28 of 31; so do we. It fixes the `*1/*21` call we print as
    `*2/*21` — a phasing decision the reads settle on their own, 7 fragments to 0, so the
    read-adjudication item above buys that call without naming a noncommercial license in
    our UI — and it loses NA19908's `*1/*46`, where it cannot choose between two
    partitions of the same four variants and reports both. Of the two neither caller
    gets right, one it gets wrong identically to us. The one thing it does better is
    flag itself: the call it misses is the one call it does not mark `PASS`, which is an
    argument for the uncertainty item, not for adopting it.
    `scripts/getrm/caller-augmentation.md` has the table and the per-sample copy numbers.
  - BWA-FastAlign (https://github.com/zzhofict/BWA-FastAlign, bioconda `bwa-fastalign`
    1.0.0) trialled Nov 2026 and **not adopted**: it cannot run on the 16 GB machine we
    tell people is enough. Its identity claim does hold. At 8 threads on 4,000,000
    NA12878 pairs against our own `pypgx_grch38.fasta`, all 8,053,056 records are
    field-for-field identical to `bwa mem` 0.7.17 — the only differences anywhere in the
    file are an `@HD` line bwa omits and an `MQ:i:` mate-MAPQ tag it adds — and it is
    1.9 to 2.3 times faster (2.19x at 1 thread, 1.94x at 8, 1.92x at 14, 2.30x at 20),
    which is under its claimed 2.3 to 3.3x at every thread count a deployment would use.
    But it holds its whole index resident: **17.5 GB to align, flat from 1 thread to 20**,
    against bwa's 5.2 GB, and under a 14 GB address-space cap it exits without aligning a
    read (`[fmt_restore_sa] Failed to allocate 6370217992 bytes`). Building the index
    takes 21.9 GB of RAM and 1 h 17 m and leaves 23.09 GB on disk, against bwa's 4.53 GB,
    54 m and 5.41 GB, and `scripts/build-align-index.sh` is a documented host-side
    prerequisite. Adopting it would mean raising the stated minimum to about 32 GB in
    exchange for roughly 2x on one step of one input lane, with byte-identical calls, so
    there is no accuracy to set against the cost. Two findings are worth keeping anyway:
    its `.alt` handling is bwa's unchanged, so the ALT-locus advice above is not specific
    to bwa's implementation; and `fastalign index` aborts outright on references below
    about 50 MB (`[create_fmt_from_bwt] inconsistent fmt_size`, signal 6), leaving an
    index with no `.fmt` — a bug worth reporting upstream, since a small test contig is
    how anyone would first try it. Its issue #8 segfault at exactly 14 threads did not
    reproduce here. Re-measure only if a release stops holding the suffix array resident.
  - Consider BWA-FastAlign as an opt-in aligner for the FASTQ lane on Acceptable (64 GB)
    and Preferred (128 GB) hardware, never as the default. It fits there: 17.5 GB resident
    to align, plus the run's Java heaps (Nextflow 4 GB, HAPI 2 GB) and about 2 GB idle,
    is about 26 GB. The gain is speed only, since the output is identical. It is about 2x
    on the alignment step of one lane, and that lane takes 20 GB of reads by default
    (`FASTQ_MAX_UPLOAD_BYTES`), which is a panel or an exome. It would matter only for
    whole-genome FASTQs with the cap raised. Decide after two measurements on the 30x
    NA12878 reverted to FASTQ:
    - what share of the lane's wall time alignment actually takes, beside sorting,
      duplicate marking and indexing;
    - whether the calls match the default bwa mem run (#367).

    If it is adopted, it needs:
    - an explicit setting, not a guess from the host's RAM;
    - its index built by an opt-in script (21.9 GB RAM, 1 h 17 m, 23 GB beside bwa's
      5.4 GB index, which the ALT re-alignment still needs);
    - gatk-api's memory limit raised;
    - a third `ALIGN_ENGINE` value, through the same pipes as bwa mem (#367 already sets
      read groups with `-R` and sorts outside GATK);
    - a credit in the report;
    - a fallback to bwa mem on any non-zero exit, since upstream has no release and open
      segfault reports.

## Reporting

### Call adequacy (AMP/CAP Tier 1)

**DONE 2026-11-12.** A gene's verdict is withheld when the run could not assess an allele
from the AMP/CAP minimum ("Tier 1") set for that gene. `app/pharmcat/amp_tier1.py` holds
the table (one citation per gene, each allele name taken from real PharmCAT output rather
than from the papers, since AMP writes DPYD's Tier 1 as `c.1905+1G>A` and PharmCAT writes
`c.1905+1G>A (*2A)`); `app/reports/tier1_gate.py` empties the row and routes it down the
existing "Genes without a call" path.

MEASURED, and the reason this exists: the full `pharmcat_pipeline` -- preprocessor
included, NEITHER assume-reference flag, no PyPGx anywhere -- reported `CYP2C9 Normal
Metabolizer, Activity Score 2.0` from 2 of 88 positions and `CYP2C19 *2/*2 Poor
Metabolizer` from 2 of 35.

Validated both directions: nothing is withheld on any of the repo's four PharmCAT
fixtures (5-37 genes each, with real `uncalledHaplotypes` lists) or on PharmCAT's own
complete example VCF, where every gene's unassessable alleles are Tier 2 or unassigned;
the 9-position chip VCF loses exactly CYP2C9 and CYP2C19, the two it called from grossly
partial data, and keeps ABCG2, IFNL3 and VKORC1.

Open:

- [DONE Dec 2026, fix/cyp2c19-tier1-read-from-the-paper] **All nine Tier 1 lists are read
  in their papers**: CYP2C9, CYP2D6 (PMC8579245), CYP3A4, CYP3A5, CYP4F2, DPYD, TPMT and
  NUDT15 (both PMC9808500), and CYP2C19 (`*2, *3, *17`), whose journal is closed to
  automated requests, in the authors' manuscript in Indiana University's repository
  (https://hdl.handle.net/1805/15738). Not read in the typeset paper by anyone here:
  its list agrees with CAP Today (Aug 2018) and Forbes et al. (Genes 2023;14:1945).
  `tests/test_amp_tier1.py` pins which genes are in which set and CYP2C19's exact alleles,
  so the distinction cannot drift. Reading the primaries paid for itself twice: a
  secondary summary had omitted CYP2D6 `*41`, and NUDT15's Tier 1 is `*3` alone where
  `*2` is the better-known name and is Tier 2.
- [DONE Dec 2026, feat/cyp2d6-copy-number-gate] **CYP2D6 adequacy now covers copy
  number.** AMP's CYP2D6 Tier 1 also requires duplications to be interrogated, which
  `uncalledHaplotypes` cannot show, so `app/reports/cyp2d6_copy_number_gate.py`
  withholds the verdict where PyPGx's copy-number models did not run: every VCF, BCF,
  gVCF and panel report, and an alignment too thin to measure. A call from small variants
  alone is in the wrong activity-score band for about 1 person in 9 (CPIC's frequency
  and activity tables). Gating only where copy number could change the band was rejected:
  it could in 93.5% of the diplotypes callable that way. A call made elsewhere and given
  to ZaroPGx is unaffected, and `REPORT_CYP2D6_WITHOUT_COPY_NUMBER` keeps the call, with
  the rate stated. Ships in 0.4.9.
  Open: the "1 in 9" (`WRONG_BAND_RATE` in `app/reports/cyp2d6_copy_number_gate.py`) was
  derived from CPIC's published frequency and activity tables by a study kept outside the
  repository, as a mean over its population groups; a script here that recomputes it from
  those tables would let anyone check it.
  Open: PharmCAT's own HTML, JSON and TSV, delivered beside the report, still carry
  the withheld call, since ZaroPGx hands it to PharmCAT as an outside call; 0.4.9 says
  so in one report alert that names the genes [DONE Dec 2026,
  feat/cyp2d6-says-pharmcat-files-show-it, fix/pharmcat-files-alert-names-the-genes]. The
  full fix is not to hand PharmCAT a call the gate will withhold, and to take the row's
  small-variant genotype and the drug-card reason from PyPGx's result (not measured;
  calls the Tier 1 gate withholds are PharmCAT's own and would still be in its files).
  On /reprocess-report a lab's CYP2D6 outside call identical to PyPGx's is taken as
  PyPGx's and withheld; telling them apart needs the override's use recorded at the
  PharmCAT call. An exome
  deep enough to reach 15x would be read as a whole genome; PyPGx is given no capture
  platform.
- [DONE Dec 2026, fix/withheld-cyp2d6-reaches-every-surface] A verdict either gate
  withholds is withheld on everything ZaroPGx writes: the Executive Summary no longer rebuilds it from
  PharmCAT's TSV, and the exported genotype says why it has none. [DONE Dec 2026,
  fix/withheld-guidance-stays-uncoded] A medication Task for advice a withheld call
  picked or left empty stays uncoded, whichever gate withheld it. [DONE Dec 2026,
  fix/withheld-cyp2d6-reaches-every-surface] Such advice also says no genotype is under
  it, in the bundle as on the page (0.4.8 sent a Tier 1-withheld gene's advice bare),
  and advice whose genes different gates withheld is marked on the page; a card with
  another gene still called says part of it has none. [DONE Dec 2026, same branch] An
  adversarial review found the withheld call still in the allele fields of exports, in
  database-built exports and the PharmCAT API, in "Applies if" labels, PharmCAT's
  notes, the fallback PDF, the rare-variant alert and a reprocessed report's summary; a
  second review found advice picked by a withheld call credited to another gene in the
  network and the actionable count, and the calls still in the saved report data and
  the /diplotypes and /messages routes; a third and a fourth found the rule too eager
  (one annotation per drug is no sign a result picked its text) and PharmCAT notes by
  rule name that still stated a call, and left the rest below. [DONE Dec 2026,
  fix/chosen-cards-stay-in-the-charts] The owner chose to keep advice a withheld result
  picked in the network, the charts and the actionable findings, labeled, as 0.4.8
  kept it, and counted for the called genes only (0.4.8 also credited the withheld
  one); its Task stays uncoded unless the withheld result was a normal one.
  Open: which card a withheld result picked is inferred from the data, as one
  annotation per drug (`app/reports/withheld.card_standing`). Checked against PharmCAT
  3.5.1's own `prescribing_guidance.json` (381 guidelines, 34 over several genes): it
  is exact for every gene a gate can withhold, since only CPIC's warfarin looks a gene
  up by "Any Result" (it has no text and is handled), and the guidelines whose
  recommendations key on different genes (FDA's F2/F5, RYR1/CACNA1S) are for genes no
  gate covers. Each annotation carries a `lookupKey` naming the genes its text was
  looked up by, so reading that, instead of inferring, is the fix if a gate ever
  withholds those or PharmCAT adds such a guideline.
- [DONE Dec 2026] **TPMT/NUDT15: the Tier 1 set stands, and PharmCAT's phenotypes no
  longer lag CPIC.** The 2025 CPIC thiopurine update (published Jan 2026) revises allele
  function and dosing, not AMP's allele selection, and AMP has published nothing newer
  than its 2022 report, so the Tier 1 set is unchanged. The lag was in the phenotypes:
  CPIC's May 2026 correction made a no-function allele with `*8` an Intermediate
  Metabolizer and PharmCAT 3.4.0 still said Possible Intermediate Metabolizer on those 38
  diplotypes (the recommendations were the same either way). The 3.5.1 bump closed it:
  re-measured 2026-12-21 against the shipped `pharmcat:0.4.8` image (PharmCAT 3.5.1),
  `scripts/pharmcat_vs_cpic.py` reports **0 phenotype differences on all 1,225 TPMT
  diplotypes**, and none on any other gene either. Run it on every PharmCAT bump: a
  later CPIC correction would reopen this silently. The two alleles it still lists as
  CPIC's alone are known: NAT2 `*76`, which PharmCAT defines without a phenotype
  ({doc}`../developer/contributing`), and NUDT15 `*2`, which it does not define (above).
- **Genes with no AMP minimum set are not gated** (SLCO1B1, CFTR, G6PD, RYR1, NAT2,
  CYP2B6, UGT1A1, F2, F5, ABCG2, IFNL3, CACNA1S). They are reported as before; AMP has
  published no minimum for them. If AMP publishes more, add them here (checked Dec
  2026: the newest set is DPYD's, 2024, which is gated).
- [DONE Nov 2026] A PharmCAT bump fails CI until the Tier 1 names are re-read from it
  (`tests/test_tier1_names_track_pharmcat.py`): a renamed allele would make the gate fail
  open silently. Same hazard class as `pharmcat_positions.vcf`.


- [DONE Oct 2026] Unified report: PharmCAT's recommendations with PyPGx's calls for the
  genes PharmCAT does not call ("P" in the Call column), and PyPGx's per-gene evidence
  (fix/pypgx-full-record).
- [DONE Nov 2026, feat/variant-rarity] Variant rarity context. Every variant behind a
  call carries its gnomAD frequency in the interactive report's evidence table -- the
  frequency in the genetic ancestry group that carries it most, that group named,
  because an overall figure hides an allele common in one group and absent from the
  rest (CYP2C19 *2 is 32% in sas against 16% overall). The Methodology paragraph of
  both reports names the calls resting on a variant seen in under 1% of people in
  every group: a median of one per report over the 61 GeT-RM genomes, four at most,
  none in 28 of them, so naming them stays short enough to print and the PDF gains no
  page. Read at report time from the annotation bundle rather than written by the
  pipeline, since a frequency is a property of the variant and not of the sample: an
  older run re-rendered gains the context, and the change needs no image rebuild.
  The mitochondrial haplogroup and its quality are in the report's mtDNA section
  (Aug 2026).
  - [DONE Nov 2026, feat/bundle-called-positions] Every variant behind a call now has
    a frequency. The bundle covered the pharmacogenes' coding exons and splice sites,
    which reached 195 of the 306 distinct variants behind PyPGx's calls over those 61
    genomes; the rest were promoter or intronic core variants (CYP2C19 *17's -806C>T,
    CYP3A5 *3's 6986A>G, VKORC1's -1639G>A) and read "No frequency data". The builder
    now cuts the frequency table over those exons and over every position PharmCAT's
    positions VCF or PyPGx's allele table names -- 1,687 positions, 260 of them
    outside the exons -- and writes that wider set as gnomad_regions.bed, which
    rarity.py reads in preference to regions.bed. regions.bed itself is byte-identical,
    because the unlisted-variant check passes it to bcftools as its scope and that is
    a different question. Measured against a bundle built by the real builder from the
    pinned sources: PyPGx 195 of 306 to 306 of 306, PharmCAT's non-reference positions
    99 of 111 to 111 of 111, every variant on every one of the 60 runs priced (was
    2,284 of 5,038 occurrences), gnomAD rows 104,808 to 107,390, gnomad.tsv.gz 1.23 MB
    to 1.26 MB, and the Methodology paragraph shorter by the clause it no longer needs
    (median 642 to 470 characters). The two position lists are pinned sources like the
    rest, at the PharmCAT and PyPGx versions the images install, with a test that the
    pins cannot drift from them. Three runs now name a rare allele whose defining
    variant had no frequency before, so the parent bullet's "none in 28" becomes
    "none in 25"; the median is still one allele named per report and the most is
    still four, and the PDF gains no page.
  - [DONE Nov 2026, feat/pharmcat-variant-table] PharmCAT's own per-gene `variants`
    (chromosome, position, rsID, call, reference allele, which alleles the position
    defines) were in its report JSON and on no report surface, so none of the 23 genes
    its matcher calls showed a variant or a frequency. The interactive report's Genes
    tab now carries a PharmCAT evidence table beside the PyPGx one, gene by gene,
    behind a disclosure each. Only the positions read as something other than
    homozygous reference: it genotypes 1,066 positions over those genes and a median
    of 14 of them differ (5 to 23 over the 61 GeT-RM genomes, across a median of 9
    genes), so the table is a dozen rows and not a thousand. A position read as
    reference is what leaves the reference allele standing there and adds nothing a
    reader can weigh; the count of those, and of the positions it could not read at
    all (median 2), is in the paragraph above the table. Interactive only, like the
    PyPGx evidence panel: the PDF stays at its page count, and the Methodology
    paragraph now says where these are instead of saying PharmCAT's genes name no
    variants.
    - Found in QA and fixed with it: 3 of the 111 variants PharmCAT reads as other
      than reference over those genomes are indels it writes differently from gnomAD
      (UGT1A1 *28 as `CAT>CATAT` against gnomAD's `C>CAT`), and the lookup said "Not
      in gnomAD" of an allele a third of the world carries. rarity.variant_key now
      reduces alleles to the minimal representation gnomAD stores, which is a no-op
      for all 5,038 variant occurrences PyPGx names and makes all 111 of PharmCAT's
      resolve.
- Standardize folder naming of generated reports (timestamp-based) and place logs under `data/logs/`
- [DONE] Display workflow ID specific Kroki/Mermaid workflow diagram in both HTML and PDF outputs
- Add clear wording: sample vs patient terminology; avoid assumptions of medical context
- Abstract report theme so cross-pipeline outputs remain stylistically consistent
- Custom reports: add a QR code containing the raw data
- [DONE Oct 2026, fix/report-recommendation-call] DPYD on unphased input. PharmCAT
  lists each allele it found as its own "Indeterminate" source call and doses from the
  one recommendation call it builds from them (30x NA12878: `c.1601G>A (*4)/c.1627A>G
  (*5)`, Normal Metabolizer, 2.0). The gene table, Executive Summary and interactive
  report showed the per-allele entries; where the source is not one diplotype they now
  show the recommendation call, as the dosing guidance does.
- [DONE Oct 2026, fix/report-sample-identifier] The sample identifier entered at upload
  (else the file header's) is the reports' "Sample ID"; every report used to print the
  job or patient UUID. Without one it says "Not provided", and the job id is the
  separate Report ID line in every report.

- [DONE Oct 2026] Unphased input: a call PharmCAT could not narrow to one diplotype is shown
  as every candidate, in every view, not the first as if certain
  (fix/report-unresolved-calls); where the guidance differs by candidate, each
  recommendation says which it applies to ("Applies if: SLCO1B1 Poor Function ...",
  fix/recommendations-per-candidate). Genes not called are named, with the reason.
- [DONE Oct 2026] Recommendation headings name their guideline (CPIC / DPWG / FDA) in
  reports from uploads; they read "General" (fix/report-guideline-source-names).
- [DONE Oct 2026] The network graph draws only genes that set the guidance, never an
  uncalled gene, and colors an unresolved call gray (fix/network-hubs-uncalled-unresolved).
- [DONE Oct 2026] The HTML report no longer ends with a debug dump of its template
  context (fix/report-no-debug-dump).
- [DONE Oct 2026] PDF layout: page 1 holds the whole disclaimer; the workflow diagram
  keeps its proportions; the genomic file header prints in full (it ran off the page) as
  an appendix after the citations; the license never opens a page alone. Major sections
  keep their own pages (decided). The Executive Summary is one page: it covers PharmCAT's
  panel, and the PDF tightens it step by step when it would run over; a section spilling
  a few lines onto a page (Alerts, Drugs, Platform and Citations) is tightened to end a
  page sooner (app/reports/pdf_fit.py; fix/report-exec-summary-one-page,
  fix/pdf-sections-fit-pages). F2 and F5 are read as called
  (fix/report-unannotated-gene-calls); score badges are legible.
- [DONE Oct 2026, fix/report-phenotype-colors] "Decreased Function" is amber, like
  intermediate metabolism. Badge colors say what the phenotype means for function against
  what is typical, not CPIC's EHR priority, which ranks the need to act (decided
  2026-10-19; `app/reports/generator.py`).

## UI/UX

- **An opt-in update check for the footer's install line.** The line added in
  0.4.4 says which ZaroPGx is running, who runs it (`ZAROPGX_OPERATOR`), and -- when
  they differ -- that the served code is not the code the image was built from. What it
  deliberately does NOT say is whether a newer release exists, because knowing that
  means asking an outside service, and this application makes no outbound request on
  its own behalf today. `tests/test_no_external_service_defaults.py` exists because
  `render_with_kroki` nearly defaulted to the public kroki.io; a clinical install
  telling GitHub that it exists and what version it runs is the operator's decision,
  not a default.

  The shape, if it is wanted: `ZAROPGX_UPDATE_CHECK`, **default off**, one value naming
  where to ask (`github`). On, the app asks once and caches the answer on disk for 24
  hours, fails silent on any error, never blocks a page render, and sends nothing but
  the request itself -- no version, no install id, no telemetry. The footer then reads
  `... · 0.4.5 available`. `configuration.md` gets the setting with the egress stated
  plainly, and `test_no_external_service_defaults.py` gets an explicit carve-out that
  names this one host rather than letting it through a general exception.

  Worth doing only if someone asks for it. The passive `releases` link already answers
  "is there something newer" for anyone who wonders, at the cost of a click.

- [DONE Nov 2026, fix/drop-vestigial-validation] The unused `is_valid` and
  `validation_errors` fields are gone from the upload response and the page.


- [DONE Oct 2026, fix/ui-stage-row-fits] The stage row and the header fit a phone: in a
  form narrower than about 520px the stages sit four to a row (they ran off the card, and
  the page scrolled sideways), and a stage's popup stays on screen
  (`tests/e2e/test_ui_smoke.py` at 320, 375 and 768px). [DONE Oct 2026,
  fix/ui-stage-row-shows-what-runs] The stages a job has no step for are faded while it
  runs, and a stage switched off stays faded through a job's updates.
- A glyph for preprocessing (e.g. liftover), which lights the GATK glyph now. mtDNA has its
  own glyph (Aug 2026).
- Unify/clean redundant text
- **Front-end test harness.** Until Oct 2026 nothing rendered the page. What existed was
  Node-executed *logic* tests: `tests/test_ui_workflow_flag_reads.py` and
  `tests/test_upload_story_coherence.py` pull the inline `<script>` out of
  `index.html`, run it against real API JSON, and assert on the HTML string (CI
  installs Node 22 so they cannot silently skip). Everything else is source-text
  assertions. There was no `package.json`, no jsdom, and no browser driver, so
  nothing computed a style, clicked anything, or looked at the page.
  That gap produced three bugs in one sitting on 2026-08-29, each invisible to
  the 1700-test suite:
  - PharmCAT popup text unreadable in dark mode (a white card inheriting the
    dark theme's body color) — needs *computed styles*, not markup.
  - Progress bar frozen for the whole liftover step — needed a live run watched
    end to end.
  - Every completed job deleting its own reports — needed a post-run check that
    the report links actually resolve.
  Cheapest useful order: (1) [DONE Oct 2026] every compose E2E lane fetches each
  `/reports/` link its completed job lists and requires a 200 with a body
  (`tests/e2e/report_links.py`); (2) [DONE Oct 2026] Playwright smoke over upload →
  progress → report in both themes, with a contrast assertion on the popups and the
  results card (`tests/e2e/test_ui_smoke.py`; with the 08-29 popup CSS put back, the
  dark theme's labels measure 1.22:1 and it fails; its VCF is hg38, and a GRCh37 job
  watched through the page on 2026-10-19 moved the bar through its 9-second liftover, 1 to
  8%, and on to 100); (3) only then consider visual snapshots.

- [DONE Nov 2026, fix/failed-job-reason] A failed job's page shows the failing step's own
  error message. [DONE Dec 2026, fix/every-failure-names-its-reason] So does a job that
  fails outside any service: Nextflow's own failure, a crash in report generation, the
  wait deadline, a run that never started.

## Data & Database

- PostgreSQL 18: add extensions; implement schemas
- [DONE] JSONB where appropriate (job, step and result metadata); escaping for special
  characters.
- Begin persisting normalized results; build lexicon layer translating between caller spelling
- [DONE Dec 2026, refactor/reference-layout] Reference material lives in one tree,
  `reference/`, laid out by build (`GRCh38/`, `GRCh37/`, then `liftover/`, `pharmcat/`,
  `annotation/`, the CRAM caches). `config/references.json` names every file with its
  build, source, SHA-256 and the services that read it; the genome downloader moves an
  older tree into place and leaves links at the old names.

## FHIR & Exporting

- [DONE Nov 2026, feat/fhir-input-method] The FHIR bundle says how its genotypes were
  obtained, in `Observation.method`. [DONE Dec 2026, feat/fhir-genomic-study-analysis] The
  genomic study names its analysis, a Procedure with the IG's `genomic-study-analysis`
  profile carrying the same method concept and the GRCh38 build.

- [DONE Oct 2026, feat/fhir-push-hapi] The FHIR bundle validates against the HL7 Genomics
  Reporting IG 3.0.0 profiles with no errors (HAPI FHIR 8.12 `$validate` with the IG
  loaded, tx.fhir.org for LOINC and SNOMED CT). The 30x NA12878 bundle had 731 errors:
  observations without the Genetics category, a Task code outside LOINC LL4049-4, the
  genomic study's category. The XML bundle is now FHIR XML; before, no FHIR parser could
  read it. Warnings left: no narrative, no performer, recommendations matching two of the
  IG's profiles, HGNC codes no reachable terminology server checks
  (docs/samples/README.md).
- [DONE Oct 2026, feat/fhir-push-hapi] `POST /fhir/push/workflow/{job_id}` sends a job's
  bundle to the bundled HAPI server (`FHIR_SERVER_URL`) as a transaction, on request
  only; pushing again updates in place and deletes the job's resources the bundle no
  longer has (tagged `urn:zaropgx:job-id`). A server that is down gives 502; the job is
  untouched. `tests/test_fhir_push_hapi.py` runs it against a throwaway HAPI
  (`ZAROPGX_FHIR_TEST_URL`).
- [DONE Oct 2026, feat/ui-fhir-push-button] A finished job's results on the web page have
  a **Push to FHIR server** button (with `HAPI_FHIR_ENABLED` and `FHIR_EXPORT_ENABLED`
  on). It calls the push endpoint for that job and shows what the server created,
  updated and deleted, or why the push failed: the server unreachable, the bundle
  refused, or no answer after the bundle was sent, when the server may have stored it
  (`X-FHIR-Push-Outcome`). Bundled server only: the page does not choose or configure
  another.
- [DONE Nov 2026, feat/fhir-auto-push] `FHIR_AUTO_PUSH=true` pushes each completed job's
  bundle to the FHIR server. Off by default.
- [DONE Oct 2026, feat/fhir-coded-implications] Phenotypes are therapeutic implications of
  their genotypes, coded from the IG's LOINC answers where one says the same thing, text
  elsewhere (table in docs/samples/README.md). Each drug's implication cites its genes'
  phenotype implications in `derivedFrom` rather than repeating them as the IG's examples
  do (decided Oct 2026). Open: codes for G6PD's terms and the hedged calls, if LOINC or the
  IG adds them.
- [DONE Dec 2026, feat/fhir-medication-recommendation-codes] A medication Task
  carries ClinPGx's three prescribing tags as inputs, and a LOINC `Task.code` only
  where a reviewed row in `config/medication_recommendation_codes.json` matches the
  recommendation sentence; advice a withheld call picked or left empty stays uncoded. CPIC's
  API flags are not the source: they were false on all 2,159 recommendations
  (checked 2026-12-14), including the 1,178 whose text says to avoid the drug or
  consider an alternative.
- [DONE Nov 2026, feat/fhir-rxnorm-drugs] Drugs carry RxNorm codes
  (`config/rxnorm_drugs.json`); rebuild it with `scripts/build_rxnorm_drugs.py` on every
  PharmCAT bump.
- [DONE Oct 2026, feat/hapi-genomics-ig] The bundled HAPI server loads the Genomics
  Reporting IG 3.0.0 and the two packages it depends on, so its `$validate` checks a bundle
  against the IG's profiles. They are pinned files in `docker/fhir-server/packages/`, not
  downloads: the IG changes every year or two, so it is updated with the code (decided
  2026-10-19). Offline, `$validate` does not check LOINC, SNOMED CT or HGNC codes. How to
  call it and how to update the packages: docs/developer/architecture.md.
- High/Low risk for the HLA, MT-RNR1 and malignant hyperthermia phenotypes is provisional:
  CPIC's EHR priority for the result, said in a note on each (Oct 2026, kept coded for
  now). Revisit if the IG, LOINC or CPIC gives these results terms of their own.
- Move HAPI's schema from Hibernate `update` to HAPI's migration tool at the next HAPI
  upgrade. It is a manual step per install, and the tool marks an existing schema as
  migrated without checking it, so diff it against a tool-built schema first.
- Export to an outside EHR/PHR (a configurable server, authentication). [DONE Dec 2026,
  feat/fhir-outside-server] `FHIR_SERVER_URL` can name another server from `.env`, with
  HTTP Basic credentials in the URL or a bearer token in `FHIR_SERVER_TOKEN`. Open: an EHR
  that issues tokens itself (SMART backend services, OAuth2 client credentials) needs
  ZaroPGx to obtain and refresh them; the page still pushes to whatever the setting names.
- Explore Fasten as a bridge for import/export to HAPI FHIR. [ANSWERED Dec 2026: no]
  Fasten On-Prem (github.com/fastenhealth/fasten-onprem, GPL-3.0) was archived read-only
  on 2026-07-18; its last release, v1.1.3, is from October 2024. Its README: it "is not
  able to import data from healthcare providers directly" and takes manual entry or
  uploaded FHIR bundles; it names no FHIR export and no genomics. A ZaroPGx bundle could
  be uploaded into it by hand, but it is not a maintained bridge to or from HAPI.
- Export a GA4GH Phenopacket (schema v2, ISO 4454:2022) beside the FHIR bundle, for
  research, rare-disease tools and the individual, not hospitals. Not built yet. What fits
  the schema as designed:
  the unlisted-variant screen's ClinVar-classified variants (a diagnosis naming ClinVar's
  condition, holding a `VariantInterpretation` with ClinVar's class, the VCF record, HGVS,
  gene and zygosity; a prediction-only variant is `NOT_PROVIDED`, its score in the
  description), the results that name a condition (malignant hyperthermia
  susceptibility, MT-RNR1 aminoglycoside-induced hearing loss, G6PD deficiency; how to
  code a susceptibility is to be checked), and the subject, biosample, files and versions.
  What does not fit: diplotypes, metabolizer phenotypes, activity scores, the CPIC, DPWG
  and FDA recommendations, withheld verdicts, caller agreement. A variant can only sit in
  a diagnosis of a disease, so these go nowhere, never into a slot that changes their
  meaning (a star allele as `PATHOGENIC`); the phenopacket lists the FHIR bundle in
  `files` instead. To check: whether HPO or another ontology has metabolizer-status terms
  for `phenotypic_features`. Build with `phenopackets` (PyPI, BSD-3, the schema's own
  classes); test with `phenopacket-tools validate` (GPL-3.0, test-time only) on the
  NA12878 30x job. The HL7 Phenomics Exchange IG (its FHIR form) is R4, 1.0.0-ballot only.

## Security & Privacy

- [DONE Oct 2026] Self-hosted deployments never transmit genomic data externally. Audited
  Oct 2026: every service URL the app and sidecars fall back to names a compose service
  (pinned by `tests/test_no_external_service_defaults.py`), and the only other outbound
  traffic is reference and bundle downloads. htslib's fallback of fetching a CRAM's
  reference sequences from EBI by MD5 is closed (Oct 2026; the mtdna image's htslib 1.19
  did it by default): every alignment reader sets a local-only `REF_PATH`
  (`/reference/cram-cache/...`), pinned by the same test.
- Add cookie/consent footer for public deployments with per-user access gating (configurable via `.env`)
- Add Privacy Policy and legal page

## Installation

- **0.5: a native installer**, so ZaroPGx is easier to run and reaches a broader
  audience. Not started.

## Docker & CI/CD

- [DONE Oct 2026] 0.4.0 is published: the `v0.4.0` tag main's `bootstrap.sh` clones, and
  the eight `zaromicsresearch/zaropgx-*` images at `0.4.0` (which `compose.yml` pulls,
  3b1fc3a) and `latest`. It fixes the two stages 0.3.2's genome-downloader failed on a
  fresh install (fix/downloader-reference-staging): grch37 was fetched over `ftp://`, which
  `requests` cannot do, and the PharmCAT reference tarball's chown failed under rootless or
  userns-remapped Docker. Found by running `bootstrap.sh` end to end on a clean daemon.
- [DONE Oct 2026, fix/sidecars-read-shared-inputs] Services read an alignment on the
  shared /data volume in place instead of each storing an upload copy: on 30x NA12878
  the 41.2 GB copies in `data/temp/mtdna/` and `data/temp/zarohla/` (about 124 GB at
  once with the upload) and PyPGx's are gone, and the BAM run took 17 minutes against
  35 to 42 in the three runs before it.
- [DONE Oct 2026, fix/sidecars-read-shared-inputs] A CRAM or SAM job no longer keeps
  the BAM it was converted to in its report folder (41 GB beside 25 MB of reports); a
  FASTQ job still publishes its aligned BAM, that lane's product.
- [DONE Oct 2026, fix/downloader-drop-archives] The genome downloader removes each
  archive once its FASTA is indexed (3.7 GB: the three .fa.gz and PharmCAT's tarball),
  on existing installs too.
- [DONE Dec 2026, fix/annotation-bundle-memory] The genome downloader's annotation build
  stays inside its 2 GB limit. It held each gnomAD range whole, 3 GB on chr19, and was
  killed and restarted where Docker could not swap enough.
- [DONE Oct 2026, fix/nextflow-no-docker-socket] nextflow no longer mounts the Docker
  socket: no process declares a container, so nothing used it, and it made the
  container that runs the unauthenticated POST /run root-equivalent on the host. Rootless
  installs need no socket remap.
- [DONE Oct 2026, fix/zarohla-reference-mount] zarohla mounts `/reference` for its
  `REF_PATH`, so a CRAM posted to it directly can be decoded.

- [DONE] Clean compose stack; prefer `compose.yml` naming and remove legacy `docker-compose.yml` if redundant
- [ANSWERED Dec 2026: no, feat/release-script] Build the Docker Hub images in a GitHub
  action. A release publishes the images that were run: `scripts/release.py candidate`
  builds all eight once from the release commit, the local install runs them, and
  `publish` pushes those same images and checks the registry's digests against them.
  An action would publish images nobody ran. CI builds them for its e2e run only.
- [DONE Dec 2026, chore/dev-mode-is-gone] Clean up deprecated flags. `ZAROPGX_DEV_MODE` was
  the last: it is out of the templates and no longer read, except to warn an older `.env`.
- [DONE Nov 2026, fix/downloader-global-noop] CI's flake8 syntax check covers `docker/`
  and `scripts/` too.

## Documentation

- Achieve complete docs curation
- [DONE] Example `.env` guidance and local Docker build/run: `.env.example`,
  `docs/user/installation.md` (setup and options), `docs/user/configuration.md`
  (every key).

## Engineering

- Modularize large Python modules into smaller, focused files to improve readability and maintainability

## Open Questions

- Where should indexing responsibility live (always regenerate vs recognize existing)?
  (Answered in practice, Oct 2026: a current index beside the file is reused, otherwise
  made. A BAM's uploaded index is used once it has been checked against the data, Nov
  2026, above.)
- How to unify pipeline progress across heterogeneous inputs (FASTQ/BAM/VCF)? (In
  part answered Oct 2026: steps weighted by measured duration per input path.)
- Which schema to implement, ultimately?
- Visualizations: what would be useful?
- Should we integrate ClinPGx datasets directly for annotations, instead of (or alongside) a lexicon layer?