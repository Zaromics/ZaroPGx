---
title: Input formats
---

# Input formats

| Input | Accepted | Before the common pipeline |
|---|---|---|
| VCF (`.vcf`, `.vcf.gz`) | GRCh38; GRCh37/hg19 is lifted over | nothing, or liftover |
| BCF | as VCF | converted to VCF (bcftools) |
| gVCF | GRCh38; GATK `<NON_REF>` or DeepVariant-style `<*>` reference blocks | genotyped (GATK GenotypeGVCFs) |
| BAM, SAM | GRCh38 | SAM converted to BAM (samtools) |
| CRAM | GRCh38, written against one of three references (below) | converted to BAM (samtools) |
| FASTQ | short reads, up to 20 GB by default | aligned to GRCh38 (bwa-mem) |
| 23andMe, AncestryDNA | accepted, read onto PharmCAT's positions by rs identifier; most genes will not be callable | matched by rs identifier (no liftover) |
| MyHeritage, FamilyTreeDNA, Living DNA, other rsID genotype tables, Illumina GenomeStudio reports | as 23andMe | matched by rs identifier (no liftover) |
| PLINK (`.bed` + `.bim` + `.fam`, or `.ped` + `.map`) | as 23andMe; the files are uploaded together | read into one genotype table, then matched by rs identifier |
| `.zip`, `.txt.gz`, `.csv.gz` holding one of the above | as what is inside | unpacked |
| BED of regions, FASTA, T2T-CHM13 | refused, with the reason | |

One data file per analysis; a FASTQ's two mates count as one, and so do a PLINK fileset's files.
A VCF, BCF or gVCF must hold one sample; a PLINK fileset or a genotyping report holding several
is analyzed for the one named as the sample identifier. Index files (`.bai`, `.crai`, `.csi`, `.tbi`, `.idx`) may be added. A `.bai` or
`.csi` uploaded with a BAM is read against the data and kept beside it if it
indexes that file; if it does not, the page says so and the pipeline indexes the
BAM itself. For every other input the pipeline makes its own index — a CRAM, SAM
or FASTQ becomes a BAM that is indexed as it is written, and a VCF is indexed in
moments. Only FASTQ has a size limit.

Every input then runs the same steps: PyPGx, mitochondrial calling (unless switched off),
PharmCAT with PyPGx's and the other tools' calls as outside calls, and the reports.
Alignments also get HLA typing, and a VCF made from their reads at every PharmCAT position.

## Variant Call Format (VCF)

A VCF usually lists only the sites where the sample differs from the reference, so a
position with no record in it may match the reference or may not have been sequenced at
all. PyPGx reads it as the reference ([pypgx#142](https://github.com/sbslee/pypgx/issues/142)).
So ZaroPGx checks the positions PyPGx calls each gene from (its star alleles' defining
variants). A gene with no genotype at any of them (no record, or only `./.`) is not
called. A gene with a genotype at some is called, with a note saying how many of the
rest were read as the reference. The report shows both. A `./.` is never passed to
PyPGx, which would fill it in from population data.

With "Assume absent sites = reference" on ({doc}`usage`), positions with no record count
as reference and need no note; `./.` positions still do. Turn the option on only for a
whole-genome call set. Even then, *GSTM1* is called present when both its copies are
deleted, since a VCF does not record that deletion.

The VCF ZaroPGx makes from an alignment or a gVCF carries header lines (`##ZaroPGx_…`)
saying which genes and positions had reads. They are read only in the run that wrote them.
An uploaded VCF's are ignored, a VCF ZaroPGx wrote included: a file can be edited or
filtered after export (to `PASS` records, say, which drops the reference calls), and its
header would then claim reads its records no longer show. To have the reads counted, upload
the alignment or the gVCF itself.

### Processing path: VCF
```
VCF → [liftover, if GRCh37] → PyPGx and [mtDNA] → PharmCAT → reports
```

## Binary Call Format (BCF)
BCF is the binary encoding of a VCF. It holds exactly the same variant records, so nothing is lost by converting one — but the analysis tools in the stack decide what a file is from its *name*, so ZaroPGx converts it for real (`bcftools view -O z`, plus a tabix index) before anything else sees it, rather than relabelling it. The conversion runs inside ZaroPGx and fails the job loudly if it produces an empty or malformed VCF.

Because the file that gets analyzed is a VCF, every VCF caveat applies to a BCF upload: no HLA typing, degraded accuracy for *CYP2D6*, and degraded accuracy for genes whose phenotypes depend on structural or copy-number variants. A GRCh37/hg19 BCF is converted first and then lifted over to GRCh38, exactly as a GRCh37 VCF is.

A gVCF that has been written as a BCF is routed to the gVCF lane below rather than this one — the `##GVCFBlock` records are read out of the binary header to catch it.

### Processing path: BCF
```
BCF → bcftools (VCF conversion) → [liftover, if GRCh37] → PyPGx and [mtDNA] → PharmCAT → reports
```

## Genomic VCF (gVCF)
A gVCF records *reference-confidence blocks* alongside the variant calls. PharmCAT refuses a gVCF, so ZaroPGx genotypes it first with GATK `GenotypeGVCFs`: over PharmCAT's positions, then over everything else. Reference genotypes at the pharmacogene positions come from your file's reference blocks rather than being assumed, which makes a gVCF a better input than a plain VCF.

PharmCAT's assume-reference checkboxes are not applied to a gVCF. Positions your file does not cover stay no-calls. PyPGx reads the genotyped VCF, which keeps no reference blocks, so the conversion also records which of PyPGx's genes, and which of the positions PyPGx defines their alleles at, the blocks show reads over; a gene with none at its positions is not called, and a call missing some says how many it read as the reference. The conversion measures the genes in ZaroPGx's copy of PyPGx's tables, which leaves out *MT-RNR1* (the mtDNA step calls it); a gene it did not measure is read as an uploaded VCF's, and not called without a genotype at its positions. A position the conversion leaves a no-call is not passed to PyPGx; under a call, it is counted in the call's note.

Measured end to end on a real GATK gVCF (2026-11-14): HaplotypeCaller `-ERC GVCF` over the
102 pharmacogene intervals of the public NA12878 30x alignment, 1,140,050 records, uploaded
as it was written. The report said *"1,223 of PharmCAT's 1,226 positions carried a call,
and 0 were not covered by the file and remain no-calls. 3 more were covered but not called
with confidence"* — which agrees with counting the file's own blocks against PharmCAT's
positions directly. The calls match GeT-RM's consensus for that sample for every gene a
gVCF can determine: CYP2C9 \*1/\*2, CYP2C19 \*1/\*2, CYP3A5 \*3/\*3, NAT2 \*4/\*5,
SLCO1B1 \*1/\*15, TPMT \*1/\*1, and CYP2B6, CYP3A4 and CYP4F2 \*1/\*1. CYP2D6 comes
back \*3/\*4 against GeT-RM's \*3/(\*68)+\*4, the hybrid being structural and invisible
without reads, and HLA is not called at all, there being no reads to type it from — both
expected, and both the limits a gVCF shares with any variant-only input.

Measured on 1000 Genomes' DRAGEN 3.7.6 gVCFs of NA07048 and NA07055 (2026-12-15), made
against GRCh38 with the decoy and HLA contigs: those 2,911 contigs are not in ZaroPGx's
reference and are skipped, and nothing ZaroPGx reads lies on them. Against GeT-RM's
consensus, PharmCAT's calls from the gVCF match for 18 of the 21 gene calls GeT-RM
gives that PharmCAT makes; the plain VCF of the same run gives 4, the rest no-calls or
unresolved alternatives. The three that differ: *DPYD* c.2846A>T, called in both
samples, which the reads carry and GeT-RM's assays may not test, and *CYP2B6* \*1/\*6
against GeT-RM's \*6/(\*27), the second allele tentative.

The report states:

- **How much of PharmCAT's position list your file covered.** Positions without a reference block are no-calls.
- **Whether the reference-confidence allele was renamed**, and that nothing else about the blocks changed.
- **That genotypes are re-derived** from the recorded likelihoods, and may differ from your caller's. A reference call needs a reference confidence of 20 over at least 7 reads; a variant needs a genotype quality of 20 and, from a GATK gVCF, a call quality of 30. Anything else is a no-call.
- An indel PharmCAT cannot match stays a no-call, as with a plain VCF.

### Reference blocks written `<*>` (DeepVariant)

Accepted. `GenotypeGVCFs` reads GATK's `<NON_REF>` reference blocks and no others, so ZaroPGx renames that allele while it stages your file. The genotyping then runs as it does for a GATK gVCF, with one difference: a variant is kept on its genotype quality alone, not on a call quality as well.

That is because `GenotypeGVCFs` recomputes the call quality from your caller's likelihoods with GATK's own prior. DeepVariant's likelihoods are calibrated and stop in the 50s, where HaplotypeCaller's run to the hundreds, so a confident DeepVariant heterozygote comes out with a call quality just under 30. Measured on DeepVariant 1.10's public HG003 whole-genome gVCF: GATK gave the same genotype as DeepVariant at every one of its 21 calls at PharmCAT's positions, with genotype qualities of 22 to 50, but a call quality under 30 for 13 of them, *DPYD* c.1627A>G, *CYP2C19* \*17 and *UGT1A1* \*80 and \*28 among them. Held to a call quality of 30, those were no-calls, and across the genome only 1.97 million of DeepVariant's 4.82 million calls reached PyPGx. Held to genotype quality 20 alone, all 21 are kept, and 4.41 million genome-wide, each with DeepVariant's own genotype; the rest are DeepVariant's own calls below genotype quality 20, and no call is added that DeepVariant did not make.

The rename is a rename. Only the allele's *name* in the ALT column changes; the blocks themselves, their genotypes, their qualities and their read depths are your caller's, as it wrote them. DeepVariant's own documentation gives `TC,<*>` as a variant record — the symbolic allele sits beside the real one — so renaming it is enough to make the file readable without touching anything that carries information. The report says the rename happened and how many records it touched.

Measured on a synthetic GRCh38 gVCF over PharmCAT's 1,226 positions (GATK 4.7.0.0): the renamed file genotypes clean in 2.3 seconds, 1,361 of its rows are reference calls and one is the variant the file carried, and no symbolic allele survives into the output.

`bcftools convert --gvcf2vcf` is not used, having been measured and rejected twice: on a GATK gVCF it keeps the `<NON_REF>` alleles, and on a `<*>` one it keeps `<*>` on every row it writes — 86,227 rows from 1,225 blocks, one per base, because expanding a block is its purpose. PharmCAT refuses both outputs.

Refused, with the reason:

- **Reference blocks with no alternate allele at all** — ALT `.`, the block's extent in INFO `END`. This is what `bcftools call -g` writes, measured with bcftools 1.24:

  ```
  chr10  94762900  .  A  .  .  .  END=94762974;MIN_DP=30  GT:DP  0/0:30
  ```

  Renaming is not available here: there is no allele to rename, and these blocks record no genotype likelihood for a non-reference allele (`GT:DP`, no `PL`), so `GenotypeGVCFs` has nothing to genotype. Supporting the shape means expanding the blocks over PharmCAT's positions without GATK — a different conversion, not yet built. Genotype the file with your caller's own tool and upload the VCF. Do not filter the reference blocks out by hand: that deletes your variants too.
- **A gVCF carrying no recognizable reference block** in the records that were read. Renaming cannot add an allele that is not there, and `GenotypeGVCFs` genotypes every record and stops on the first one without the allele *after* writing part of its output — so this is refused at upload rather than partway through a run.

Every VCF caveat applies: no HLA typing, and degraded accuracy for *CYP2D6* and for structural and copy-number variants. One sample only.

### Processing path: gVCF
```
gVCF → GATK GenotypeGVCFs ×2 (VCF conversion) → PyPGx and [mtDNA] → PharmCAT → reports
```

## Binary Alignment Map (BAM)

For aligned input (BAM, CRAM, SAM, and FASTQ once aligned), PharmCAT gets a call at each of its positions, made from your reads. Reference needs at least 7 good reads for the reference and next to none for anything else; a variant needs a confident call (genotype quality 20). Anything else is a no-call, so a gene your data did not cover is reported as not called, not as normal. PharmCAT's assume-reference checkboxes are not applied. The report states how many positions were called, had no reads, or were uncertain. PyPGx's genes are judged at the positions PyPGx defines their alleles at, not anywhere in their regions, which overlap (*UGT1A4*'s and *UGT1A6*'s span *UGT1A1*'s first exon): a gene with no reads at any of its positions is not called, and a call missing some says how many it read as the reference. With whole-genome depth, a gene PyPGx counts copies of is left to its copy-number model, which reads no reads as a deletion.

Structural variants (gene deletions, duplications and hybrids, such as *CYP2D6* \*5, \*36 and \*68, or *GSTM1*, *GSTT1* and *UGT2B17* deletions) are called by PyPGx from read depth, normalized against the *VDR* gene, for GRCh38 whole-genome data only: the alignment needs a median depth of at least 15x at a set of loci no pharmacogene panel targets. A targeted panel does not qualify, because depth across capture targets is too uneven to count gene copies from one sample, and its genes get calls from small variants alone, as every VCF, BCF and gVCF's do. The report marks each call PyPGx made this way "Copy number not assessed", with the reason ({doc}`reports`). PyPGx has no copy-number model for *CYP2C19* or *SLCO1B1*; from the same whole-genome data, ZaroPGx checks both for deletions itself (*CYP2C19* \*36 and \*37, *SLCO1B1* \*48 and \*49), from PyPGx's read depth and control gene ({doc}`reports`).

GRCh38 also carries alternate copies of some loci as ALT contigs, among them *CYP2D6*, *UGT2B17*/*UGT2B15* and *HLA-A*, *-B* and *-C*. PyPGx reads only the main chromosomes (and GSTT1's ALT contig, `chr22_KI270879v1_alt`; against a GRCh38 without it, GSTT1 is not called and the report says why), so a read whose alignment is on an ALT copy is a read it never sees. An alignment to a GRCh38 with ALT contigs that is not ALT-aware puts many of these genes' reads on the ALT copy as their primary alignment, and many of the rest at mapping quality 0, which PyPGx also ignores. Measured on NA12878's 30x genome: aligned without ALT-awareness, 529 reads over *CYP2D6* stayed on the main chromosome, 48% of them at mapping quality 0, where its published, ALT-aware alignment has 1,570, 5.8% at mapping quality 0; PyPGx would have had 275 usable *CYP2D6* reads instead of 1,479 (*UGT2B15*: 2,460 reads, 67% at mapping quality 0, instead of 5,106, 0.6%). In ALT-aware mode (the reference's `.alt` file beside its index, as NA12878's published 1000 Genomes BAM was made), BWA keeps a read's alignment on the main chromosomes whenever it has a hit there, and writes its hit on the ALT copy only as a supplementary record, a copy PyPGx does not need; only a read with no hit outside the ALT contigs is placed there (NA12878's BAM has 1 such read on these loci's ALT contigs, beside 16,404 supplementary copies). Such a file is normally read as it is.

So when an alignment, ALT-aware or not, has reads on the *CYP2D6* or *UGT2B17*/*UGT2B15* ALT contigs (20 or more whose primary alignment is there; supplementary and secondary records are not counted), ZaroPGx aligns the reads of that locus again, to GRCh38's main chromosomes (BWA-MEM through GATK's BwaSpark, with the index the FASTQ lane uses, then duplicates marked), and PyPGx and PharmCAT's positions read those genes from the new alignments; every other gene is read as uploaded. The report says so under Alerts and Warnings, with each gene's read count and mapping-quality-0 share before and after. It needs the alignment index (`scripts/build-align-index.sh`). Without it, or if the re-alignment fails, the genes are flagged beside their calls and under Alerts and Warnings, with the reason: their calls may be wrong. Without reads on the ALT contigs, a gene is still flagged where more than half its reads had mapping quality 0. Aligning to a GRCh38 without ALT contigs (an analysis set such as NCBI's no-ALT set) avoids all of this, and BWA in ALT-aware mode (the reference's `.alt` file beside its index) nearly all. HLA typing is not affected: OptiType is given every read in the MHC and on its ALT contigs, whatever its mapping quality.

### Processing path: BAM
```
BAM → [HLA typing] → PyPGx (VCF at PharmCAT's positions, then star alleles) and [mtDNA] → PharmCAT → reports
```

## CRAM

A CRAM stores reads as differences from the exact reference sequences it was written against, so it can only be decoded with those sequences. ZaroPGx decodes CRAMs written against:

- UCSC hg38;
- the 1000 Genomes GRCh38 analysis set with decoys and HLA (`GRCh38_full_analysis_set_plus_decoy_hla`);
- NCBI's GRCh38 no-ALT analysis set, whose sequences are all among the two above.

The genome downloader keeps their sequences in a local reference cache (about 5.3 GB) once its other downloads finish, and a CRAM is decoded with whichever sequences it names. A CRAM written against any other reference is refused before conversion, with a message naming the contigs that cannot be decoded. Convert such a file to BAM with its own reference (`samtools view -b -T <that FASTA>`) and upload the BAM, which needs no reference.

### Processing path: CRAM
```
CRAM → samtools (BAM conversion) → then as BAM
```

## SAM

### Processing path: SAM
```
SAM → samtools (BAM conversion) → then as BAM
```

## FASTQ: accepted up to 20 GB

Short-read FASTQ, single-end or an R1/R2 pair uploaded together. ZaroPGx aligns it to GRCh38
with bwa-mem (bundled in GATK), marks duplicates, then runs the BAM path. The two files of a
pair must be mates of one run. The alignment index must have been built first
(`scripts/build-align-index.sh`; see {doc}`installation`).

Upload both files of a paired-end run. R1 alone can miss heterozygous variants in *CYP2B6* and *CYP2D6*.

Measured end to end (2026-11-14) on the input this lane is for — a targeted panel, not a
genome: 898,855 read pairs over the 102 pharmacogene intervals, taken from the public
NA12878 30x alignment and uploaded as a pair. The platform was read out of the read names
(ILLUMINA, mean read length 150 bp), the reads were aligned, duplicate-marked and run
through the BAM path, and the report scored **38 of 40 against GeT-RM's consensus for that
sample (0.950), and 35 of 35 of its firm values (1.000)** — both disagreements resting on
a parenthesised, single-assay GeT-RM value. HLA came back exact on all three genes:
A\*01:01/A\*11:01, B\*08:01/B\*56:01, C\*01:02/C\*07:01.

Refused, with the reason:

- **Long reads** (Oxford Nanopore, PacBio). Align them with minimap2 against GRCh38 and upload the BAM or CRAM.
- **Over 20 GB in total**, unless `FASTQ_MAX_UPLOAD_BYTES` sets another limit ({doc}`configuration`). This covers targeted panels and exomes, not whole genomes. Align whole-genome reads yourself (nf-core/sarek, or `bwa-mem` against GRCh38) and upload the BAM or CRAM.
- **More than the free disk can hold.** Alignment keeps several BAM-sized files at once until it finishes, up to about 9 times the gzipped FASTQ's size in all (measured: 6 times, on 1 GB of reads; an uncompressed FASTQ counts as a third of its size), so the GATK service checks the free disk before it starts and refuses with how much is needed and how much is free.
- **No detectable sequencing platform.** The platform is read from the read names, which SRA re-exports lose. Upload the original run files, or align the reads yourself.

The limit is about disk and time: alignment is slow, and a whole genome would take hours. Whether duplicate marking fits the GATK service's memory at whole-genome scale has not been tested. An aligned BAM or CRAM is much faster, and a GRCh38 VCF is fastest.

## Consumer genotyping arrays (23andMe, AncestryDNA): accepted, and short

ZaroPGx reads a 23andMe or AncestryDNA raw-data export and analyzes it. Expect a short report: a chip carries under a third of the positions PharmCAT calls on, and most genes will be reported as not called rather than guessed at.

### How your file is read

**By rs identifier, not by coordinate.** Each `rs` number in your file is matched to PharmCAT's own GRCh38 record for that position, and your genotype is read against that record's alleles. Your file's own coordinates are never used, so nothing depends on a liftover.

That is not the obvious design, and the obvious one is wrong. A chip's coordinates are build 37, so the natural route is `bcftools convert --tsv2vcf` followed by the same liftover a GRCh37 VCF gets. Measured, that **silently drops `rs6025` — Factor V Leiden**: a homozygous-reference chip row becomes `REF=T ALT=.`, the reference allele at that position differs between GRCh37 and GRCh38, and Picard cannot swap a reference allele with an alternate that is not there. Seven of PharmCAT's 1,226 positions are exposed to the same failure. A chip reports *observed bases*, which belong to your DNA rather than to a reference build, so the rs number is the stable key.

**Both vendor layouts give the same answer.** AncestryDNA writes the two alleles in two columns where 23andMe writes one genotype in one, which is the kind of difference that produces wrong genotypes rather than an error if it is read naively (fed to `bcftools convert --tsv2vcf` as-is, `rs6025 1 169519049 T T` comes out `T N 0/1` -- a reference call turned into a heterozygote against an allele that does not exist). Measured on the shipped image, with the same 211 genotypes written in each vendor's shape: both are read as 209 usable genotypes carried onto PharmCAT's positions, and the two output VCFs are identical record for record.

Rows that cannot be carried are counted, not guessed at: a no-call (`--`), the `I`/`D` insertion-deletion coding (which names no sequence — the `UGT1A1*28` TA repeat is one of these), an internal probe id with no `rs` number, and a base that matches neither allele in PharmCAT's record, which is a strand problem rather than a genotype.

### What you will and will not get

**PyPGx does not run.** It calls copy number from read depth and a chip has no reads, so there is nothing for it to do — and running it would actively harm the result, which is the reason these files were refused for a long time. See below.

**A gene is reported only where your file can determine it.** Where the file cannot assess an allele that the AMP/CAP minimum set for that gene requires, the gene is reported as not called, naming the alleles that were missed. See [Reports](reports.md#when-a-gene-is-not-called-because-the-test-could-not-see-enough-of-it).

In practice a chip determines the genes defined by a single position — `ABCG2`, `IFNL3` and `VKORC1` among those PharmCAT reports — and declines the rest. Those three carry CPIC guidance (rosuvastatin and allopurinol; peginterferon; warfarin sensitivity), so the report is short rather than empty. `F2` and `F5` are called from a chip too, but PharmCAT's reporter carries no guideline annotation for them and so leaves them out of its gene section.

### Why this was refused for so long

Measured against the 1,226 positions in PharmCAT's own `pharmcat_positions.vcf` (22 genes, 157 of the positions *CYP2D6*), counting each vendor's published manifest — which is the union of every revision of that chip, and therefore an upper bound on any individual file:

| | 23andMe v3 | v4 | v5 | AncestryDNA v1 | v2 |
|---|---:|---:|---:|---:|---:|
| **All positions** | 183 (14.9%) | 193 (15.7%) | 229 (18.7%) | 43 (3.5%) | 380 (31.0%) |
| **CYP2D6** (157) | 22 | 23 | 25 | 2 | 14 |
| CYP2C9 (88) | 15 | 16 | 22 | 2 | 7 |
| CYP2C19 (35) | 17 | 19 | 17 | 5 | 8 |
| NUDT15 (20) | 0 | 0 | 1 | 0 | 0 |

Only 222 of 23andMe v5's 229 are SNVs, so its real ceiling is 18.1%. A newer chip is not uniformly a better pharmacogenomic chip: v5 covers fewer *CYP2C19* markers in the gene window than v4 does (17 against 19).

The variants that define the common star alleles are absent by name. 23andMe v5 has no `rs3892097` (`CYP2D6*4`, roughly 20% allele frequency in Europeans), no `rs1065852` (`*10`, the most common East Asian allele), and neither `rs16947` nor `rs1135840` (both core to `*2`); it also lacks `rs28371686` (`CYP2C9*5`) and `rs7900194` (`CYP2C9*8`). `rs35742686` (`CYP2D6*3`) and `rs3064744` (the `UGT1A1*28` TA repeat) are absent from every version of every vendor. And no chip, by any method, can detect the gene duplications and deletions that decide the phenotype for *CYP2D6* and several other genes.

**PharmCAT alone does not degrade honestly, measured.** Run through its own full pipeline on a 9-position array-derived VCF — preprocessor included, with neither assume-reference flag, and PyPGx nowhere in the run — PharmCAT declined every gene it had no position for, but reported `CYP2C9 *1/*1, Normal Metabolizer, Activity Score 2.0` from 2 of that gene's 88 defining positions, and `CYP2C19 *2/*2, Poor Metabolizer` from 2 of 35. A gene it sees a little of gets a confident verdict. ZaroPGx now withholds such a verdict itself, against the AMP/CAP minimum allele set for the gene — see [Reports](reports.md#when-a-gene-is-not-called-because-the-test-could-not-see-enough-of-it).

PyPGx makes it worse rather than causing it. ZaroPGx runs PyPGx too and hands its calls to PharmCAT as outside calls, and an outside call overrides a no-call. PyPGx's maintainer, on array input ([pypgx#142](https://github.com/sbslee/pypgx/issues/142)): missing loci "will be falsely treated as homozygous reference even though there might be variants." So a 23andMe v5 file with no `rs3892097` yields `CYP2D6 *1/*1`, and the report tells a `CYP2D6 *4/*4` poor metabolizer they metabolize codeine and tamoxifen normally. That is a confident wrong answer, not an incomplete one.

PharmCAT's own FAQ reaches the same conclusion: consumer-array data has "limited overlap with most of the gene definitions used by PharmCAT, which will result in very few callable alleles and therefore not very useful reports."

Upload sequencing data for a complete result, in a format from the table at the top: a VCF (GRCh38, or GRCh37 to be lifted over), BCF or gVCF, a BAM, CRAM or SAM, or FASTQ. A chip's report is worth having, but it is not a substitute for one.

### Other genotype exports

MyHeritage, FamilyTreeDNA, Living DNA, Genes for Good, DNA.Land, SelfDecode, WeGene and tellmeGen raw-data downloads are read the same way, by rs identifier. Upload the download as the vendor gave it: a `.zip` is opened and the one genotype file in it analyzed, and FamilyTreeDNA's `.csv.gz` is unpacked. The vendor is read from the file's own first lines, so the plan and the report name it. Several of these vendors write exactly 23andMe's column header, and until 0.4.6 their files were taken for 23andMe's and quoted 23andMe's chip coverage.

A file's own coverage is counted when it is read and stated in the report. The table above is measured for 23andMe and AncestryDNA only; no other vendor's manifest has been counted, so nothing is claimed about them in advance.

**A table you made yourself** is read too, if its header row names an rs identifier column (`rsid`, `snp`, `name`, `marker`, `id`) and either a genotype column (`genotype`, `result`, `call`, `gt`) or two allele columns (`allele1`, `allele2`). Tab, comma and space separated files are all read.

**An Illumina GenomeStudio report** (the `[Header]` ... `[Data]` final report) is read from its `RsID` column where it has one and its `SNP Name` otherwise. A report holding several samples, like any table with a sample column, is analyzed for the sample whose `Sample ID` is given as the sample identifier; without one it is refused, listing the samples it holds. A name with spaces is entered as it is ("Sample 1"); a character the sample identifier cannot hold, such as `#`, is entered as `_`, which is how the list writes it.

**A PLINK fileset** is uploaded as its files together: `.bed`, `.bim` and `.fam` (binary), or `.ped` and `.map` (text), chosen at once or zipped together. The sample analyzed is the one whose individual ID (the `.fam`'s second column) is given as the sample identifier; a fileset of one sample is analyzed whatever the sample identifier says. The same individual ID in two families is refused rather than guessed between. A `.ped` written with numbers for alleles (`--recode 12`) is refused, because which base each number stands for cannot be known.

#### Strand

Every consumer vendor reports the reference's plus strand, and their files are read that way. A PLINK fileset does not record its strand, and an Illumina report in Forward or Top alleles is not on the reference's strand, so for these the strand is established from the data:

- A genotype whose bases match PharmCAT's alleles only once complemented is complemented. At a position whose two alleles are not each other's complement (C/T, A/G and the like), nothing else explains such bases.
- At an A/T or C/G position both strands read the same, so no data can say which strand it was reported on. These are kept only when the file has shown at least ten other positions and not one of them needed complementing. Otherwise they are left out, because reading one on the wrong strand swaps reference and variant without any sign that it happened.

The report counts both.

## Reference Genome Support
- **GRCh38/hg38** — analyzed directly; the build every result is reported on.
- **GRCh37/hg19 VCF or BCF** (Legacy) — **lifted over to GRCh38 automatically** before analysis, using GATK Picard `LiftoverVcf` with UCSC's hg19→hg38 chain. A real coordinate conversion, not a contig relabelling. Variants that cannot be mapped are dropped and the step reports how many; the run fails if more than half of them cannot be lifted. A BCF is converted to a VCF first, then lifted. A native GRCh38 VCF remains the most reliable input.
- **GRCh37/hg19 gVCF** — **accepted**, and genotyped before it is lifted. PharmCAT's position list exists in GRCh38 coordinates only, so it is expressed in GRCh37 once (cached, and re-derived whenever PharmCAT's list changes), the reference-confidence pass runs over positions your file actually contains, and the result is lifted to GRCh38 afterwards — the same liftover a GRCh37 VCF takes. All of PharmCAT's positions lift in both directions; if any ever failed to, the conversion refuses rather than genotyping over a partial list. One thing is given up: PyPGx's gene regions are GRCh38, so its coverage is not read from your reference blocks and its genes are checked for genotypes instead, as for an uploaded VCF.
  Measured end to end (2026-11-14) on a gVCF built over PharmCAT's own positions in GRCh37:
  the projection was derived and cached as `pharmcat_positions.GRCh37.<digest>.vcf` with
  **1,226 of 1,226** positions, the file was genotyped against `ucsc.hg19.fasta`, and the
  result lifted back with **1,175 variants lifted, 0 dropped as unliftable** — the file
  carrying 1,175 of the 1,226 positions, the rest being indels it did not represent. The
  same list lifted independently with Picard gives 1,226 of 1,226, none rejected. That file
  was synthetic, so it measures the projection, the genotyping and the lift, and says
  nothing about calling accuracy: there is no public GRCh37 alignment here to call a real
  one from.
- **GRCh37/hg19 BAM, CRAM or SAM** — **not accepted.** Liftover converts variants that have already been called. Aligned reads are analyzed by calling variants out of them first, and that call reads each gene from its GRCh38 position — on GRCh37 reads those positions are wrong (GRCh38's *CYP2D6* window sits roughly 400 kb from GRCh37's), so you would get star alleles that are not yours rather than an error. Call variants against GRCh37/hg19 yourself and upload the VCF, or realign the reads to GRCh38/hg38.
- **T2T-CHM13 (any format)** — **detected and refused for now; support is in development.** ZaroPGx reads the assembly out of the file's own contig lengths, or out of its `##reference=` line, and declines the upload. Nothing downstream would catch a CHM13 file: PharmCAT's preprocessor normalizes against GRCh38.p13 without checking which assembly the input is on, and `bcftools norm -c ws` *swaps* a mismatched reference allele rather than failing — so the report would carry confidently wrong star alleles. There is no automatic liftover for it, and doing one yourself is not a workaround either: the published T2T chains exclude GRCh38's alternate haplotype contigs, so *GSTT1* (on `chr22_KI270879v1_alt`) cannot come across at all, only about 60% of T2T's segmental duplications have a clear GRCh38 orthologue — the *CYP2D6*/*CYP2D7*/*CYP2D8* cluster is one such region — and no published work characterises *CYP2D6* or *CYP2C19* in CHM13. Call your variants against GRCh38/hg38, or realign to it, and upload that.
