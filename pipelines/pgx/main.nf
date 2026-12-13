nextflow.enable.dsl=2

/*
  Comprehensive PGx Nextflow pipeline
  
  Optimal workflow (FASTQ input - per workflow_logic.md):
    FASTQ -> OptiType/HLA calling (parallel) + GATK alignment -> BAM -> PyPGx -> PharmCAT
  
  Alternative workflows:
    CRAM/SAM -> GATK conversion -> BAM -> OptiType/HLA + PyPGx -> PharmCAT
    BAM -> OptiType/HLA + PyPGx -> PharmCAT  
    VCF -> PyPGx -> PharmCAT (quick pipeline, no HLA)
    GRCh37/hg19 VCF -> GATK LiftoverVcf (via gatk-api) -> GRCh38 VCF -> PyPGx -> PharmCAT
    BCF -> bcftools view (via gatk-api) -> bgzipped VCF -> the vcf lane above, liftover included
    gVCF -> GATK GenotypeGVCFs x2 (via gatk-api) -> plain bgzipped VCF -> the vcf lane above

  Inputs/Outputs are file-path based; integration with FastAPI will pass params.

  HTTP error handling: service calls use `curl -sS --fail-with-body` so that an HTTP
  error is an error. Plain curl exits 0 on 4xx/5xx, writes the error document where the
  result belongs, and lets the process carry on - the failure then surfaces much later
  as a bare "exit status (1)" from some downstream step, pointing nowhere near the call
  that actually failed. --fail-with-body (curl >= 7.76; the image ships 8.5.0) fails the
  call while keeping the server's message, which the caller echoes to stderr. -sS
  replaces the old `2>service.log` redirect, which was swallowing curl's own diagnostic
  into a work-dir file nobody reads; on stderr it reaches .command.err and therefore
  Nextflow's error report. Three call sites are deliberately exempt and say so inline:
  PyPGxGenotypeAll, UnlistedVariants and PyPGxReadPhase.

  A 4xx is the service refusing this input (a CRAM compressed against another FASTA,
  a file too large, a malformed VCF), and the same input is refused again. Those calls
  exit 65, which nextflow.config's errorStrategy terminates on instead of retrying:
  the retry re-sent the whole input, so NA12878's 15 GB CRAM took 7 minutes to be
  refused rather than 3. A 5xx, or no response (000), still exits 1 and is retried,
  except /align-fastq's 507 (too little free disk), which is a refusal too.
*/

params.input          = params.input ?: ''
// The second mate of a paired-end FASTQ upload. Blank means single-end, and it is only
// read by the fastq branch. A path the app created, like --input, and staged as a
// `path` input -- which Nextflow escapes -- never interpolated as a value.
params.input2         = params.input2 ?: ''
params.input_type     = params.input_type ?: ''  // vcf|bcf|gvcf|bam|cram|sam|fastq
params.patient_id     = params.patient_id ?: ''
params.report_id      = params.report_id ?: ''
params.reference      = params.reference ?: 'hg38'
params.outdir         = params.outdir ?: "data/reports/${params.patient_id}"
params.skip_hla       = params.skip_hla != null ? params.skip_hla : false
params.skip_pypgx     = params.skip_pypgx != null ? params.skip_pypgx : false
// skip_gatk covers the conversions that run inside the gatk-api container
// (FastqToBAM/CramToBAM/SamToBAM, BcfToVCF and GVCFToVCF). It is rejected outright for
// fastq/cram/sam/bcf/gvcf, where there is no other route to a file the rest of the
// pipeline can read - see the guard below.
//
// It is NOT, however, a no-op for vcf/bam: LiftoverVCF is a gatk-api process too, and
// the vcf lane invokes it on source_build grch37/hg19/b37 whatever skip_gatk says. So
// unticking GATK on a GRCh37 VCF still lifts the file. That is the safe direction -
// everything downstream is GRCh38-only, and honouring the toggle here would analyze the
// file on the wrong coordinates - but it is not what the toggle promises, and this
// comment used to claim the opposite. Making the toggle refuse a GRCh37 VCF the way it
// refuses a BCF is the change to consider, not making it skip the lift.
params.skip_gatk      = params.skip_gatk != null ? params.skip_gatk : false
// skip_report is the ZaroPGx custom-report toggle. It is honoured, but app-side,
// not here: no process in this pipeline reads the param below. It is carried this
// far so the app stops silently dropping it - declared on NextflowRunRequest,
// emitted on the argv - and declared here so it shows up in the run's resolved
// params. There is no report process in this pipeline to gate. The gate that
// actually suppresses the report is upload_router.py's final-stages handler
// (_handle_final_stages_progression_sync), which skips generate_report() when
// needs_report is false; needs_report also drops the step template in
// app/services/workflow_registry.py. That app-side gate is the only thing acting
// on the toggle - declaring the param here is not a second line of defense. A
// report process added to this pipeline later must gate on it itself.
params.skip_report    = params.skip_report != null ? params.skip_report : false
// sample_identifier is a free-text, user-supplied field. It is DELIBERATELY not a
// pipeline param: a `val`/`params` string is interpolated verbatim into the shell
// block (Nextflow escapes only `path` inputs), so a value containing a double quote
// breaks out of the surrounding quoting and the rest runs as shell - unauthenticated
// code execution in the pipeline container, which reads and writes all of /data.
// The value now travels to PharmCATRun as the SAMPLE_IDENTIFIER environment variable
// (set by the runner, exactly as JOB_ID already is) and is referenced there as
// "$SAMPLE_IDENTIFIER".
// A bash variable expansion is data, never re-parsed as code, whatever it contains -
// which is the structural fix, not a smarter escape. Do not reintroduce a
// params.sample_identifier that any shell block interpolates.
params.pharmcat_absent_to_ref = params.pharmcat_absent_to_ref ?: 'false'
params.pharmcat_unspecified_to_ref = params.pharmcat_unspecified_to_ref ?: 'false'
// source_build: the build the *input file* is expressed against, as detected by the
// app's header inspector (empty when it is already GRCh38 or unknown). When it names
// GRCh37/hg19 and the input is a VCF, the LiftoverVCF process converts the file to
// GRCh38 coordinates before anything else touches it. This is deliberately separate
// from params.reference, which names the TARGET build the pipeline analyzes against
// (hg38): conflating the two is how a GRCh37 file used to sail through on its
// original coordinates. The value is interpolated into a shell block below, so the
// runner (docker/nextflow/runner.py) allowlist-validates it exactly as it does
// params.reference; do not widen that alphabet.
params.source_build   = params.source_build ?: ''
// mtDNA calling via the mtdna sidecar (mutserve + haplogrep3 + haplocheck, from
// mtDNA-Server 2 v2.1.16). DEFAULT TRUE (skipped) -- deliberately the odd one out
// among the skip_* flags above, which all default to false. The UI toggle
// (needs_mtdna, WorkflowOptions) and upload_router's own skip_mtdna computation
// (app/api/routes/upload_router.py) now exist and default the same way: off
// unless the user opts in. This default is the fallback for any caller that
// posts to the runner without setting the field at all -- e.g. a direct
// nextflow /run call that bypasses upload_router -- which must land on the
// same safe "skipped" state a real job gets when its toggle is unchecked, not
// silently start producing mtDNA results. Keep this true in lockstep with
// upload_router's own default; do not "fix" this default in isolation.
params.skip_mtdna     = params.skip_mtdna != null ? params.skip_mtdna : true

// FASTQ alignment. Short-read FASTQ under the size cap (FASTQ_MAX_UPLOAD_BYTES, 20 GB
// unless set), single-end or an R1/R2 pair, whose platform is detectable from its read
// names, is accepted at ingest and sets needs_alignment, which mints the gatk_alignment
// StepTemplate in app/services/workflow_registry.py. GATK has bundled bwa-mem as a JNI
// native since GATK 4, so no extra aligner is installed anywhere -- the endpoint runs
// FastqToSam, BwaSpark and MarkDuplicatesSpark (the combined
// BwaAndMarkDuplicatesPipelineSpark cannot do single-end). A mate arrives as `fastq2`;
// with none it is the 0-byte placeholder, and the `[ -s ]` test below tells the two apart.
process FastqToBAM {
    tag "align_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path fastq
    // The second mate, or the 0-byte assets/empty.tsv placeholder for single-end. The
    // shell below tells the two apart with `[ -s ]`: a real FASTQ is never empty, and
    // the placeholder always is.
    path fastq2
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    path "*.bam", emit: bam

    shell:
    '''
    set -euo pipefail
    # The reads go by path when they are on the shared /data volume (bin/input-args).
    input-args file shared_input "!{fastq}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} "${IN[@]}" )
    if [ -s "!{fastq2}" ]; then
      input-args file2 shared_input2 "!{fastq2}" > input2.args
      mapfile -d '' -t IN < input2.args
      CURL_ARGS+=( "${IN[@]}" )
    fi
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=gatk_alignment )
    fi
    # gatk-api, which has carried an aligner all along: GATK bundles bwa-mem as a JNI
    # native (libbwa.Linux.so inside the fat jar), so /align-fastq now runs FastqToSam,
    # BwaSpark and MarkDuplicatesSpark instead of answering 501. The endpoint was what
    # was missing, not the tool.
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o align_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/align-fastq); then
      echo "gatk-api /align-fastq returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s align_response.json ]; then cat align_response.json >&2; fi  # no body when nothing answered
      # 507 too: too little free disk for the alignment, which a retry a moment
      # later finds the same.
      case "$HTTP_CODE" in 4??|507) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    BAM_PATH=$(python3 - <<'PY'
import json; import sys
data=json.load(open('align_response.json'))
print(data.get('bam_path') or data.get('bam') or '')
PY
)
    # Linked, not copied: gatk-api wrote it on the shared volume, where the next
    # services read it in place. publishDir above copies it into the report folder:
    # aligned reads are this lane's product, and /data/results goes when the job ends.
    test -n "$BAM_PATH" && ln -s "$BAM_PATH" .
    '''
}

// CRAM to BAM conversion.
//
// Posts step_name=gatk_cram_sam_to_bam -- ONE name shared with SamToBAM below, not the
// per-process gatk_cram_to_bam/gatk_sam_to_bam this used to send. The app mints a Job's
// steps from the StepTemplates in app/services/workflow_registry.py and then looks each
// incoming status update up by EXACT step_name (app/services/job_service.py); a name
// with no minted step 404s and the UI leaves that step at [pending] for as long as the
// conversion runs. The app-side vocabulary has only ever carried the single name --
// workflow_stages.STEP_TO_STAGE, the progress calculator's bands and canonical order,
// and index.html's glyph map all say gatk_cram_sam_to_bam -- so every CRAM and SAM
// upload hung there, on two supported, shipping input lanes.
//
// One name is also the honest model, not just the smaller diff: a job has exactly one
// input type, so at most one of these two processes can ever run in it, and both land in
// the same GATK progress band. Two names would be two spellings of a step that can never
// co-occur. If a future process needs its own name, add the StepTemplate first --
// tests/test_pipeline_step_names_are_registered.py fails the build if it does not exist.
process CramToBAM {
    tag "cram2bam_${patient_id}"
    // Not published: the converted BAM is the upload in another format, 41 GB for a
    // 30x genome, and kept it doubled the input's footprint for good. It is linked
    // below, read in place by the services, and goes with /data/results at job end.

    input:
    path cram
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    path "*.bam", emit: bam

    shell:
    '''
    set -euo pipefail
    input-args file shared_input "!{cram}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} "${IN[@]}" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=gatk_cram_sam_to_bam )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o cram_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/cram-to-bam); then
      echo "gatk-api /cram-to-bam returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s cram_response.json ]; then cat cram_response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    BAM_PATH=$(python3 - <<'PY'
import json; import sys
data=json.load(open('cram_response.json'))
print(data.get('bam_path') or data.get('bam') or '')
PY
)
    test -n "$BAM_PATH" && ln -s "$BAM_PATH" .
    '''
}

// SAM to BAM conversion. Posts the same step_name as CramToBAM above -- see that
// process's comment for why the two share one name and what the mismatch broke.
process SamToBAM {
    tag "sam2bam_${patient_id}"
    // Not published: the converted BAM is the upload in another format, 41 GB for a
    // 30x genome, and kept it doubled the input's footprint for good. It is linked
    // below, read in place by the services, and goes with /data/results at job end.

    input:
    path sam
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    path "*.bam", emit: bam

    shell:
    '''
    set -euo pipefail
    input-args file shared_input "!{sam}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} "${IN[@]}" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=gatk_cram_sam_to_bam )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o sam_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/sam-to-bam); then
      echo "gatk-api /sam-to-bam returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s sam_response.json ]; then cat sam_response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    BAM_PATH=$(python3 - <<'PY'
import json; import sys
data=json.load(open('sam_response.json'))
print(data.get('bam_path') or data.get('bam') or '')
PY
)
    test -n "$BAM_PATH" && ln -s "$BAM_PATH" .
    '''
}

// OptiType HLA calling on an alignment. The ONLY HLA path, for every lane that reaches a
// BAM (bam, cram, sam, fastq). It used to be billed as the "less optimal" fallback to a
// raw-FASTQ route; that route crashed on every panel FASTQ without HLA capture and was
// removed. This one is safer: zarohla counts MAPQ>=1 reads on HLA-A/-B/-C on the alignment before
// converting anything, so "no HLA reads" is an observed fact, not an OptiType crash.
process OptiTypeHLAFromBAM {
    tag "hla_bam_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path bam
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    path "*.hla_calls.tsv", optional: true, emit: hla
    path "hla_result.json", emit: hla_json

    shell:
    '''
    set -euo pipefail
    input-args file shared_input "!{bam}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} "${IN[@]}" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=hla_typing )
    fi
    # An HTTP error here used to be swallowed: the error JSON landed in hla_result.json,
    # the parser below found no HLA- keys, and the run completed reporting no HLA calls -
    # indistinguishable from OptiType legitimately finding none. Untick OptiType
    # (--skip_hla) to opt out of HLA typing; a failing service is not that.
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o hla_result.json -w '%{http_code}' "${CURL_ARGS[@]}" http://zarohla:5000/call-hla); then
      echo "zarohla /call-hla returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s hla_result.json ]; then cat hla_result.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    python3 - <<'PY'
import json,sys
data=json.load(open('hla_result.json'))
results=data.get('results') or {}
lines=[]
# zarohla gives OptiType's pair as "B*08:01,B*56:01". PharmCAT's outside-call
# diplotype is "*08:01/*56:01": handed the comma form, it strips only the first gene
# letter and reports the call as "*08:01,B*56:01". (The phenotypes were still right.)
for gene,call in results.items():
    if call and gene.startswith('HLA-'):
        alleles=[a.strip() for a in call.split(',') if a.strip()]
        alleles=['*'+a.split('*',1)[1] if '*' in a else a for a in alleles]
        lines.append(f"{gene}\t{'/'.join(alleles)}")
if lines:
    open('pharmcat.hla_calls.tsv','w',encoding='utf-8').write('\\n'.join(lines)+'\\n')
PY
    '''
}

// Mitochondrial calling via the mtdna sidecar (mutserve + haplogrep3 +
// haplocheck, from mtDNA-Server 2 v2.1.16). Supplies MT-RNR1, which PharmCAT
// cannot call itself -- pharmcat_positions.vcf has no chrM position, which is
// why MT-RNR1 is configured as an outside call in config/genes.json.
process MtdnaCall {
    tag "mtdna_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path variants_file
    val patient_id
    val report_id
    val input_type
    val source_build
    val absent_to_ref
    val outdir

    output:
    path "pharmcat.mtdna.tsv", optional: true, emit: mtdna
    path "mtdna_result.json", emit: mtdna_json
    path "mtdna_report.html", optional: true, emit: mtdna_report
    path "mtdna_variants.vcf.gz", optional: true, emit: mtdna_vcf

    shell:
    '''
    set -euo pipefail
    case "!{input_type}" in
      bam|cram|sam) input-args file shared_input "!{variants_file}" > input.args ;;
      *) printf '%s\0%s\0' -F "file=@!{variants_file}" > input.args ;;
    esac
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -X POST -F patient_id=!{patient_id} -F report_id=!{report_id} \
                -F input_type=!{input_type} -F reference_genome=!{source_build} \
                -F absent_to_ref=!{absent_to_ref} "${IN[@]}" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=mtdna_analysis )
    fi
    # --fail-with-body for the same reason as the OptiType processes above: an
    # error JSON landing in the result file, parsed for keys that are not there,
    # is indistinguishable from a sample with no mitochondrial variants. Untick
    # mtDNA (--skip_mtdna) to opt out; a failing service is not that.
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o mtdna_result.json -w '%{http_code}' "${CURL_ARGS[@]}" http://mtdna:5000/call-mtdna); then
      echo "mtdna /call-mtdna returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s mtdna_result.json ]; then cat mtdna_result.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    python3 - <<'PY'
import json, shutil, os
data = json.load(open('mtdna_result.json'))
call = data.get('mt_rnr1')
if call:
    with open('pharmcat.mtdna.tsv', 'w', encoding='utf-8') as fh:
        fh.write(f"MT-RNR1\\t{call}\\n")
src = data.get('report_html')
if src and os.path.exists(src):
    shutil.copy(src, 'mtdna_report.html')
# The normalized chrM VCF (bcftools norm output), present on both the VCF and
# alignment paths -- unlike report_html, it does not depend on coverage or
# contamination metrics, so it is available regardless of input type.
src_vcf = data.get('chrm_vcf')
if src_vcf and os.path.exists(src_vcf):
    shutil.copy(src_vcf, 'mtdna_variants.vcf.gz')
PY
    '''
}

// BCF -> bgzipped VCF, via gatk-api's bcftools endpoint. A real re-encode, not a
// rename: docker/pharmcat's /genotype gates on the filename and its 400 is swallowed
// by the PharmCAT curl's `|| true`, so a `.bcf` carried downstream verbatim ends the
// run with no PharmCAT output and no error. BCF and VCF hold the same records, so
// nothing is lost here - the endpoint refuses (HTTP 4xx/5xx -> --fail-with-body ->
// run failure) rather than returning a file it cannot vouch for as non-empty BGZF.
// Consumer genotyping array (23andMe, AncestryDNA) -> GRCh38 VCF on PharmCAT's own
// positions, via gatk-api's /array-to-vcf. Keyed on the rs identifier, NOT on the
// chip's coordinates: converting to a b37 VCF and lifting it silently drops rs6025
// (Factor V Leiden), because a homozygous-reference chip row carries no ALT for Picard
// to swap the reference allele with. So this arm never reaches LiftoverVCF -- its
// output is GRCh38 by construction.
//
// PyPGx does not run on this lane (params.skip_pypgx, set from needs_pypgx=False):
// PyPGx reads an absent position as homozygous reference and its outside calls override
// PharmCAT's no-calls, which is the whole reason arrays were refused before.
process ArrayToVCF {
    tag "array2vcf_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path chip
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    // A fixed name, for the same reason BcfToVCF and LiftoverVCF use one: a bare
    // `*.vcf.gz` glob would also match the staged input.
    path "converted.vcf.gz", emit: vcf
    path "converted.vcf.gz.tbi", optional: true, emit: tbi

    shell:
    '''
    set -euo pipefail
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} -F file=@!{chip} )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=array_to_vcf )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o array_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/array-to-vcf); then
      echo "gatk-api /array-to-vcf returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s array_response.json ]; then cat array_response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    VCF_PATH=$(python3 - <<'PY'
import json
data = json.load(open('array_response.json'))
print(data.get('vcf_path') or data.get('vcf') or '')
PY
)
    if [ -z "$VCF_PATH" ]; then
      echo "array-to-vcf response carried no vcf_path" >&2
      if [ -s array_response.json ]; then cat array_response.json >&2; fi  # no body when nothing answered
      exit 1
    fi
    cp "$VCF_PATH" converted.vcf.gz
    [ -f "${VCF_PATH}.tbi" ] && cp "${VCF_PATH}.tbi" converted.vcf.gz.tbi || true
    '''
}


process BcfToVCF {
    tag "bcf2vcf_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path bcf
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    // A fixed name, for the same reason LiftoverVCF uses one: a bare `*.vcf.gz`
    // glob would also match anything the staged input happened to be called.
    path "converted.vcf.gz", emit: vcf
    path "converted.vcf.gz.tbi", optional: true, emit: tbi

    shell:
    '''
    set -euo pipefail
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} -F file=@!{bcf} )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=bcf_to_vcf )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o bcf_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/bcf-to-vcf); then
      echo "gatk-api /bcf-to-vcf returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s bcf_response.json ]; then cat bcf_response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    VCF_PATH=$(python3 - <<'PY'
import json
data = json.load(open('bcf_response.json'))
print(data.get('vcf_path') or data.get('vcf') or '')
PY
)
    if [ -z "$VCF_PATH" ]; then
      echo "bcf-to-vcf response carried no vcf_path" >&2
      if [ -s bcf_response.json ]; then cat bcf_response.json >&2; fi  # no body when nothing answered
      exit 1
    fi
    cp "$VCF_PATH" converted.vcf.gz
    # Bring the tabix index along if the sidecar made one (downstream re-indexes otherwise).
    [ -f "${VCF_PATH}.tbi" ] && cp "${VCF_PATH}.tbi" converted.vcf.gz.tbi || true
    '''
}

// gVCF -> plain genotyped bgzipped VCF, via gatk-api's GATK GenotypeGVCFs endpoint.
// Not a re-encode like BcfToVCF above: PharmCAT 3.4.0 DETECTS and REFUSES a gVCF (by
// filename, by ##GVCFBlock header, or by a reference-block data row), so the bytes have
// to stop being a gVCF's. Two GenotypeGVCFs passes joined with `bcftools concat -a`:
// PharmCAT's own positions emitted with --include-non-variant-sites, so the hom-ref
// calls at PGx loci are the gVCF's own reference-confidence data rather than PharmCAT's
// --absent-to-ref fabrication, plus every other variant for PyPGx and the mtDNA sidecar.
// The endpoint refuses (HTTP 4xx/5xx -> --fail-with-body -> run failure) rather than
// returning a file it cannot vouch for as non-empty BGZF with at least one record.
process GVCFToVCF {
    tag "gvcf2vcf_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path gvcf
    val patient_id
    val report_id
    val reference
    // The build the UPLOAD is expressed against, as the app detected it. A GRCh37 gVCF
    // is genotyped against GRCh37 at PharmCAT's positions lifted down to it, and the
    // sidecar comes back GRCh38; the merged VCF stays GRCh37 for LiftoverVCF below.
    // Same param the liftover gate reads, so the two cannot disagree about the build.
    val source_build
    val outdir

    output:
    // A fixed name, for the same reason BcfToVCF and LiftoverVCF use one: a bare
    // `*.vcf.gz` glob would also match the staged input. It must also never be
    // `*.g.vcf*` -- PharmCAT condemns that filename as a gVCF whatever the content --
    // which is a second reason not to derive it from the upload's name.
    path "genotyped.vcf.gz", emit: vcf
    path "genotyped.vcf.gz.tbi", optional: true, emit: tbi
    // PharmCAT's own input: its positions alone, each a call or a no-call written in
    // PharmCAT's representation (gatk_api.judge_pgx_pass). Same name and subdirectory
    // as PyPGxBam2Vcf's, for the same reason: required, and outside any VCF glob.
    path "pharmcat/pharmcat_positions.vcf.gz", emit: pharmcat_vcf

    shell:
    '''
    set -euo pipefail
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F source_build=!{source_build} -F patient_id=!{patient_id} -F report_id=!{report_id} -F file=@!{gvcf} )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=gvcf_to_vcf )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o gvcf_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/gvcf-to-vcf); then
      echo "gatk-api /gvcf-to-vcf returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s gvcf_response.json ]; then cat gvcf_response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    VCF_PATH=$(python3 - <<'PY'
import json
data = json.load(open('gvcf_response.json'))
print(data.get('vcf_path') or data.get('vcf') or '')
PY
)
    PHARMCAT_VCF_PATH=$(python3 - <<'PY'
import json
print(json.load(open('gvcf_response.json')).get('pharmcat_vcf_path') or '')
PY
)
    if [ -z "$VCF_PATH" ] || [ -z "$PHARMCAT_VCF_PATH" ]; then
      echo "gvcf-to-vcf response carried no vcf_path or pharmcat_vcf_path" >&2
      if [ -s gvcf_response.json ]; then cat gvcf_response.json >&2; fi  # no body when nothing answered
      exit 1
    fi
    cp "$VCF_PATH" genotyped.vcf.gz
    # Bring the tabix index along if the sidecar made one (downstream re-indexes otherwise).
    [ -f "${VCF_PATH}.tbi" ] && cp "${VCF_PATH}.tbi" genotyped.vcf.gz.tbi || true
    mkdir -p pharmcat
    cp "$PHARMCAT_VCF_PATH" pharmcat/pharmcat_positions.vcf.gz
    '''
}

// GRCh37/hg19 VCF -> GRCh38 VCF, via gatk-api's Picard LiftoverVcf endpoint.
// Real coordinate conversion, not a contig rename - the sidecar normalizes contig
// naming to match the UCSC chain, runs LiftoverVcf against the GRCh38 reference,
// and refuses (HTTP 500 -> --fail-with-body -> run failure) when an implausible
// share of variants fails to lift, so a chain/prefix mismatch can never quietly
// hand a near-empty VCF to PyPGx/PharmCAT. Variants that genuinely cannot be
// lifted are dropped; the response carries the counts.
process LiftoverVCF {
    tag "liftover_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path vcf
    val source_build
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    // A fixed name, deliberately NOT a bare `*.vcf.gz` glob: the staged INPUT can
    // itself be a .vcf.gz, and a glob would emit input and output both - sending
    // the un-lifted GRCh37 file downstream alongside the lifted one. The staged
    // input can never collide with this name: an upload stages as `upload_*`, a BCF
    // that came through BcfToVCF above stages as `converted.vcf.gz`, and a gVCF that
    // came through GVCFToVCF stages as `genotyped.vcf.gz`.
    path "lifted.grch38.vcf.gz", emit: vcf
    path "lifted.grch38.vcf.gz.tbi", optional: true, emit: tbi

    shell:
    '''
    set -euo pipefail
    CURL_ARGS=( -X POST -F source_build=!{source_build} -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} -F file=@!{vcf} )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=liftover )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o liftover_response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://gatk-api:5000/liftover-vcf); then
      echo "gatk-api /liftover-vcf returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s liftover_response.json ]; then cat liftover_response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    VCF_PATH=$(python3 - <<'PY'
import json
data = json.load(open('liftover_response.json'))
print(data.get('vcf_path') or data.get('vcf') or '')
PY
)
    if [ -z "$VCF_PATH" ]; then
      echo "liftover response carried no vcf_path" >&2
      if [ -s liftover_response.json ]; then cat liftover_response.json >&2; fi  # no body when nothing answered
      exit 1
    fi
    cp "$VCF_PATH" lifted.grch38.vcf.gz
    # Bring the tabix index along if the sidecar made one (downstream re-indexes otherwise).
    [ -f "${VCF_PATH}.tbi" ] && cp "${VCF_PATH}.tbi" lifted.grch38.vcf.gz.tbi || true
    '''
}

process PyPGxBam2Vcf {
    tag "bam2vcf_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path bam
    val patient_id
    val report_id
    val reference
    val outdir

    output:
    // create-input-vcf emits a bgzipped VCF, so match .vcf.gz (a bare *.vcf never
    // matched and nextflow failed the process with "missing output" after a
    // successful conversion).
    path "*.vcf.gz", emit: vcf
    // PharmCAT's own input: a call at every PharmCAT position the reads support, and
    // nothing where they do not (see genotype_pharmcat_positions in the pypgx
    // wrapper). In a subdirectory so the `*.vcf.gz` glob above cannot match it too.
    // Not optional: without it PharmCAT would be handed PyPGx's variants-only VCF,
    // which reads every reference position as a no-call.
    path "pharmcat/pharmcat_positions.vcf.gz", emit: pharmcat_vcf
    // Each PharmCAT position's status -- reference, variant, no_reads, uncertain --
    // with its gene and reads: which positions PharmCAT will read as missing, and why.
    // The report reads it from the published directory. Optional: it explains the
    // VCF above and is not needed to use it.
    path "pharmcat/pharmcat_position_status.tsv", optional: true

    shell:
    '''
    set -euo pipefail
    input-args file shared_input "!{bam}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -X POST -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} "${IN[@]}" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=pypgx_bam2vcf )
    fi
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o response.json -w '%{http_code}' "${CURL_ARGS[@]}" http://pypgx:5000/create-input-vcf); then
      echo "pypgx /create-input-vcf returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s response.json ]; then cat response.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    read -r VCF_PATH PHARMCAT_VCF_PATH STATUS_PATH < <(python3 - <<'PY'
import json
data = json.load(open('response.json'))
print(data.get('vcf_path') or data.get('vcf') or '-', data.get('pharmcat_vcf_path') or '-',
      data.get('pharmcat_status_path') or '-')
PY
)
    if [ "$VCF_PATH" = "-" ] || [ "$PHARMCAT_VCF_PATH" = "-" ]; then
      echo "create-input-vcf response carried no vcf_path or no pharmcat_vcf_path" >&2
      if [ -s response.json ]; then cat response.json >&2; fi  # no body when nothing answered
      exit 1
    fi
    cp "$VCF_PATH" .
    # Bring the tabix index along if the sidecar made one (downstream re-indexes otherwise).
    [ -f "${VCF_PATH}.tbi" ] && cp "${VCF_PATH}.tbi" . || true
    mkdir -p pharmcat
    cp "$PHARMCAT_VCF_PATH" pharmcat/pharmcat_positions.vcf.gz
    [ -f "${PHARMCAT_VCF_PATH}.tbi" ] && cp "${PHARMCAT_VCF_PATH}.tbi" pharmcat/pharmcat_positions.vcf.gz.tbi || true
    if [ "$STATUS_PATH" != "-" ] && [ -f "$STATUS_PATH" ]; then
      cp "$STATUS_PATH" pharmcat/pharmcat_position_status.tsv
    fi
    '''
}

process PyPGxGenotypeAll {
    tag "pypgx_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path vcf
    val patient_id
    val report_id
    // The type of the file PyPGx is actually handed, which is NOT always
    // params.input_type: a `bcf` or `gvcf` run reaches here holding the converted
    // VCF, and docker/pypgx's determine_pypgx_gene_set() branches on this value (under
    // the default, auto, PyPGx genotypes PharmCAT's genes too from reads, for their copy
    // number, and leaves them to PharmCAT from a VCF). Telling it "bcf"/"gvcf" would
    // give the same call set a different gene selection than the identical VCF gets.
    // Passed as a val input rather than read off params inside the shell block,
    // because the corrected value only exists in the workflow body.
    val input_type
    val reference
    // The run's EFFECTIVE "Assume absent sites = reference", PharmCAT's own
    // (pharmcat_absent_ch): off for an input whose VCF says which genes were covered
    // (an alignment's, a gVCF's). Off, a gene a VCF has no genotype in gets no PyPGx
    // call, where PyPGx would read it as the reference sequence; see
    // genotype_evidence in the pypgx wrapper.
    val absent_to_ref
    // What the user uploaded: params.input_type, before the correction above. The
    // wrapper reads the VCF's ##ZaroPGx_ coverage lines only when this lane wrote them
    // (an alignment's /create-input-vcf, a gVCF's /gvcf-to-vcf); an uploaded VCF's or
    // BCF's own are dropped, and it is judged by its records (ZAROPGX_HEADER_PREFIX in
    // docker/pypgx/pypgx_wrapper.py).
    val upload_type
    val outdir

    output:
    path "pypgx_result.json", emit: pypgx_json
    path "*.outside.tsv", optional: true, emit: outside

    shell:
    '''
    # Don't use set -e here to allow graceful error handling
    set -uo pipefail
    # Try curl, but don't fail if it returns HTTP errors
    # Capture both stdout and stderr from PyPGx container
    # DELIBERATELY EXEMPT from the --fail-with-body rule in the header: -f already makes
    # an HTTP error a non-zero exit, and the if/else below handles it on purpose by
    # degrading to PharmCAT-only. --fail-with-body would write the error body into
    # pypgx_result.json, which the else branch overwrites anyway - no gain, and the
    # explicit degradation path is the point.
    CURL_ARGS=( -f -X POST -F genes=ALL -F reference_genome=!{reference} -F patient_id=!{patient_id} -F report_id=!{report_id} -F file=@!{vcf} -F input_type=!{input_type} )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=pypgx_analysis )
    fi
    # Always sent, even as 'false', like PharmCATRun's: the field decides, not a default.
    CURL_ARGS+=( -F absent_to_ref=!{absent_to_ref} )
    CURL_ARGS+=( -F upload_type=!{upload_type} )
    if curl "${CURL_ARGS[@]}" http://pypgx:5000/genotype > pypgx_result.json 2>pypgx_stderr.log; then
      echo "PyPGx API call succeeded" >&2
      export PYPGX_SUCCESS=true
    else
      echo "PyPGx API completely failed - bypassing PyPGx and going direct to PharmCAT" >&2
      # Create error JSON but don't create outside.tsv file
      echo '{"success": false, "error": "PyPGx service unavailable", "results": {}}' > pypgx_result.json
      export PYPGX_SUCCESS=false
    fi
    python3 - <<PY
import json,sys,os
pypgx_success = os.environ.get('PYPGX_SUCCESS', 'false').lower() == 'true'

# The genes whose calls go to PharmCAT: the wrapper's outside_call_genes. PharmCAT
# takes an outside call over its own, so under PYPGX_PHARMCAT_PREFERENCE auto, where
# PyPGx also genotypes PharmCAT's genes from reads for their copy number, PharmCAT
# keeps its calls of them. An older pypgx sends no list: then the genes PharmCAT calls
# itself (genes.json's pharmcat_can_call) are held back whatever its preference.
outside_genes = None
held_back = set()
try:
    if os.path.exists('pypgx_result.json'):
        with open('pypgx_result.json', 'r') as f:
            data = json.load(f)
        res = data.get('results') or {}
        listed = data.get('outside_call_genes')
        if isinstance(listed, list):
            outside_genes = {str(g).strip().upper() for g in listed}
    else:
        print("PyPGx result file not found, creating empty results", file=sys.stderr)
        res = {}
except (json.JSONDecodeError, IOError) as e:
    print(f"Error reading PyPGx results: {e}, creating empty results", file=sys.stderr)
    res = {}
if outside_genes is None and res:
    try:
        with open('!{projectDir}/../../config/genes.json', encoding='utf-8') as f:
            sets = json.load(f)['sets']
        held_back = {str(g).strip().upper() for g in sets['pharmcat_can_call']}
        # Except the genes PharmCAT takes from PyPGx although it calls them itself,
        # because its own definitions cannot name the allele (NUDT15 *2). Absent, or
        # not a list, nothing is preferred and PharmCAT keeps every call of its own.
        preferred = sets.get('pypgx_preferred_over_pharmcat')
        if isinstance(preferred, list):
            held_back -= {str(g).strip().upper() for g in preferred}
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"genes.json not read ({e}): every PyPGx call goes to PharmCAT", file=sys.stderr)

# Only create outside.tsv if PyPGx service was actually available
if pypgx_success:
    # Gene and diplotype only. PharmCAT derives the phenotype and activity score
    # from its own CPIC tables; an outside call that names a phenotype is taken as
    # given, and its activity score dropped. PyPGx's own phenotype (docker/pypgx
    # parse_pypgx_results) is evidence for the report, not input here: passing it
    # turned 30x NA12878's CYP2D6 *3/*68+*4 from PharmCAT's activity score 0.0
    # into "n/a".
    lines = []
    for gene, resu in res.items():
        if not isinstance(resu, dict) or not resu.get('success'):
            continue
        name = str(gene).strip().upper()
        if (outside_genes is not None and name not in outside_genes) or name in held_back:
            continue
        dip = resu.get('diplotype') or ''
        if dip:
            lines.append(f"{gene}\t{dip}")

    if lines:
        with open('pharmcat.outside.tsv', 'w', encoding='utf-8') as f:
            f.write('\\n'.join(lines) + '\\n')
        print(f"Created outside.tsv with {len(lines)} gene results", file=sys.stderr)
    else:
        print("PyPGx succeeded but no valid gene results found", file=sys.stderr)
else:
    print("PyPGx service unavailable - skipping outside.tsv creation", file=sys.stderr)
PY
    '''
}

process PharmCATRun {
    tag "pharmcat_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path vcf
    path outside_tsv, stageAs: 'pypgx_outside.tsv'
    path hla_tsv, stageAs: 'hla_outside.tsv'
    path mtdna_tsv, stageAs: 'mtdna_outside.tsv'
    val patient_id
    val report_id
    val outdir
    val absent_to_ref
    val unspecified_to_ref

    output:
    // Named after the REPORT id, not the patient id. The pharmcat sidecar builds
    // every output name from `name_base`, which is the report id, and drops them in
    // a directory carrying the report id too (docker/pharmcat/pharmcat.py). These
    // globs used to spell patient_id, so they matched nothing and - being optional -
    // published nothing without complaint.
    path "${report_id}_pgx_pharmcat.html", optional: true
    path "${report_id}_pgx_pharmcat.json", optional: true
    path "${report_id}_pgx_pharmcat.tsv", optional: true

    shell:
    '''
    set -euo pipefail
    
    # Combine PyPGx, HLA and mtDNA outside calls into a single file
    cat /dev/null > combined_outside.tsv
    [ -f "pypgx_outside.tsv" ] && cat pypgx_outside.tsv >> combined_outside.tsv
    [ -f "hla_outside.tsv" ] && cat hla_outside.tsv >> combined_outside.tsv
    [ -f "mtdna_outside.tsv" ] && cat mtdna_outside.tsv >> combined_outside.tsv

    CURL_ARGS=( -s -X POST -F patient_id=!{patient_id} -F report_id=!{report_id} -F file=@!{vcf} )
    # SAMPLE_IDENTIFIER is passed through the environment (see runner.py), NOT spliced
    # in by Nextflow interpolation. A shell variable expansion is inert data regardless
    # of its content, so a hostile value cannot break out of the quoting into shell.
    if [ -n "${SAMPLE_IDENTIFIER:-}" ]; then
      CURL_ARGS+=( -F "sample_identifier=${SAMPLE_IDENTIFIER}" )
    fi
    if [ -s combined_outside.tsv ]; then
      CURL_ARGS+=( -F outside_tsv=@combined_outside.tsv )
    fi
    # Add job_id if available
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} -F step_name=pharmcat_analysis )
    fi
    # The run's EFFECTIVE flags, decided in the workflow block (pharmcat_flags): off
    # for an input whose PharmCAT VCF was genotyped explicitly. Always sent, even as
    # 'false', because the sidecar falls back to the stack .env when the field is
    # missing -- which is how an alignment run would get them back on.
    CURL_ARGS+=( -F pharmcat_absent_to_ref=!{absent_to_ref} )
    CURL_ARGS+=( -F pharmcat_unspecified_to_ref=!{unspecified_to_ref} )
    # Under the --fail-with-body rule in the header. This call used to end `|| true`:
    # a PharmCAT that failed or did not answer let the run finish, and the job was
    # reported complete with no drug guidance, its report listing 24 of 25 genes
    # "Not called" and crediting PharmCAT with the one PyPGx called. PharmCAT is
    # where every phenotype and recommendation comes from, so its failure is the run's.
    if ! HTTP_CODE=$(curl -sS --fail-with-body -o pharmcat_result.json -w '%{http_code}' "${CURL_ARGS[@]}" http://pharmcat:5000/genotype); then
      echo "PharmCAT returned an error (HTTP $HTTP_CODE):" >&2
      if [ -s pharmcat_result.json ]; then cat pharmcat_result.json >&2; fi  # no body when nothing answered
      case "$HTTP_CODE" in 4??) exit 65 ;; esac  # refused: not retried (see header)
      exit 1
    fi
    
    # Copy outputs from mounted volume.
    #
    # The sidecar writes /data/reports/<patient_id>/<report_id>/<report_id>_pgx_pharmcat.*
    # This loop used to read /data/reports/<patient_id>/<patient_id>_pgx_pharmcat.* -
    # one directory too shallow AND the wrong stem - so it matched nothing on every
    # run. With `|| true` here and `optional: true` on the outputs, that was silent:
    # the process published no report and still exited 0. Only a standalone
    # `nextflow run` ever hit it; the app reads the sidecar's path directly.
    published=0
    for f in /data/reports/!{patient_id}/!{report_id}/!{report_id}_pgx_pharmcat.*; do
      if [ -f "$f" ]; then
        cp "$f" . && published=$((published + 1))
      fi
    done
    # PharmCAT may legitimately produce nothing, so this is not fatal - but it is not
    # nothing either, and exiting 0 without a word is what hid the bug above. Say it
    # on stderr, where .command.err and the run report will carry it.
    if [ "$published" -eq 0 ]; then
      echo "PharmCATRun published no report: nothing matched /data/reports/!{patient_id}/!{report_id}/!{report_id}_pgx_pharmcat.*" >&2
    fi
    '''
}

// The variants in the pharmacogenes that no allele definition lists (docker/pypgx's
// unlisted_variants.py): the report lists them, and flags a gene where one is
// predicted to stop or damage the protein. It reads the VCF PyPGx genotypes, so every
// input type is checked the same way, and the annotation the genome downloader built.
//
// Never fails the run. DELIBERATELY EXEMPT from the --fail-with-body rule in the
// header for that reason: whatever goes wrong, the JSON says why ("failed" or
// "not_run"), and the report says the check was not done.
process UnlistedVariants {
    tag "unlisted_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path vcf
    val patient_id
    val reference
    val outdir

    output:
    path "unlisted_variants.json"

    shell:
    '''
    set -uo pipefail
    input-args file shared_input "!{vcf}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -sS -X POST -F reference_genome=!{reference} "${IN[@]}" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} )
    fi
    if ! curl -f "${CURL_ARGS[@]}" -o unlisted_variants.json http://pypgx:5000/unlisted-variants; then
      echo '{"status": "failed", "reason": "The PyPGx service did not answer the check."}' > unlisted_variants.json
    fi
    '''
}

// What the reads say about which chromosome each heterozygous defining variant sits
// on (docker/pypgx's read_phase.py): the report compares that with the arrangement
// each printed call asserts, and says so where they disagree. PyPGx phases with
// Beagle, from a reference panel, so a pair of variants one fragment covers is
// checkable without a phaser.
//
// Only for an alignment input, and only when the alignment is on the shared volume:
// the check reads a few hundred positions and a 30x genome is tens of gigabytes, so
// it is read in place or not at all.
//
// Never fails the run, like UnlistedVariants, and DELIBERATELY EXEMPT from the
// --fail-with-body rule in the header for the same reason: the JSON says why.
process PyPGxReadPhase {
    tag "read_phase_${patient_id}"
    publishDir { outdir }, mode: 'copy'

    input:
    path vcf
    path alignment
    val patient_id
    val reference
    val outdir

    output:
    path "read_phase.json"

    shell:
    '''
    set -uo pipefail
    ALIGNMENT=$(shared-path "!{alignment}" || true)
    if [ -z "$ALIGNMENT" ]; then
      echo '{"status": "not_run", "reason": "The reads are not on the shared volume, so the arrangement the call asserts was not checked against them."}' > read_phase.json
      exit 0
    fi
    input-args file shared_input "!{vcf}" > input.args
    mapfile -d '' -t IN < input.args
    CURL_ARGS=( -sS -X POST -F reference_genome=!{reference} "${IN[@]}" )
    # --form-string: the path is sent as it is, never parsed for @, < or ;type=.
    CURL_ARGS+=( --form-string "alignment_shared_input=$ALIGNMENT" )
    if [ -n "${JOB_ID:-}" ]; then
      CURL_ARGS+=( -F job_id=${JOB_ID} )
    fi
    if ! curl -f "${CURL_ARGS[@]}" -o read_phase.json http://pypgx:5000/read-phase; then
      echo '{"status": "failed", "reason": "The PyPGx service did not answer the check."}' > read_phase.json
    fi
    '''
}

workflow {
    main:
    assert params.input : 'Missing --input path'
    assert params.input_type : 'Missing --input_type (vcf|bcf|gvcf|bam|cram|sam|fastq)'

    // GATK gate. fastq/cram/sam only reach a BAM, and bcf/gvcf only reach a readable
    // VCF, through the gatk-api container, so gating FastqToBAM/CramToBAM/SamToBAM/
    // BcfToVCF/GVCFToVCF off would leave bam_ch (or vcf_ch) empty and starve every
    // downstream channel - the pipeline would "succeed" having produced nothing, which
    // is worse than the silent-override it replaces. Refuse the combination instead.
    //
    // vcf/bam are let through, which is not the same as skip_gatk doing nothing on them:
    // a GRCh37 vcf still goes through LiftoverVCF below, which is a gatk-api process.
    // See params.skip_gatk's comment at the top of this file.
    // PyPGx must not run on a consumer array, and the combination is refused rather
    // than left to fail downstream. PyPGx reads a position the chip does not carry as
    // homozygous reference and its outside calls override PharmCAT's no-calls, which is
    // the confident wrong answer these inputs were refused for in the first place -- so
    // this is a correctness guard, not a convenience one. The app always sets the flag
    // (FileProcessor._plan_consumer_array sets needs_pypgx=False, which upload_router
    // turns into --skip_pypgx), so this fires only for a pipeline run made by hand.
    // Without it that run dies at `pypgx_result.outside.ifEmpty(...)` with "Missing
    // process or function", which says nothing about what is actually wrong.
    if (!params.skip_pypgx && ['23andme', 'ancestry', 'array'].contains(params.input_type)) {
        error(
            "--input_type ${params.input_type} requires --skip_pypgx: PyPGx reads a " +
            "position a genotyping array does not carry as homozygous reference, and " +
            "its outside calls override PharmCAT's no-calls. Running it on an array " +
            "produces a confidently wrong report rather than an incomplete one."
        )
    }

    if (params.skip_gatk && ['fastq', 'cram', 'sam', 'bcf', 'gvcf', '23andme', 'ancestry', 'array'].contains(params.input_type)) {
        error(
            "--skip_gatk is not compatible with --input_type ${params.input_type}: " +
            "converting ${params.input_type} into something the rest of the pipeline " +
            "can read requires the GATK service. " +
            "Re-enable GATK, or upload a BAM/VCF instead."
        )
    }

    // Create input channels. .first() turns the single-item queue channel
    // Channel.fromPath emits into a reusable value channel: input_ch is read once
    // by whichever per-input-type branch below consumes it, and a second time by
    // the mtDNA wiring further down (see that block's comment) -- a queue channel
    // would be drained by the first reader and the second would see nothing, the
    // same class of problem the empty_file_ch comment just below records for
    // optional outside-call inputs.
    input_ch = Channel.fromPath(params.input).first()

    // Create parameter channels  
    patient_id_ch = Channel.value(params.patient_id)
    report_id_ch = Channel.value(params.report_id)
    reference_ch = Channel.value(params.reference)
    outdir_ch = Channel.value(params.outdir)
    
    // Static empty fallback for optional outside-call inputs. A plain path value
    // (not a channel): valid as a process input AND as an .ifEmpty() default, and
    // reusable across branches — avoids the queue-consumed-twice / DataflowVariable issues.
    empty_file_ch = file("${projectDir}/assets/empty.tsv")
    // Paired-end FASTQ: the second mate, or the empty placeholder for single-end.
    // checkIfExists turns a mistyped --input2 into an error at launch instead of a
    // silently single-end run.
    mate2_ch = params.input2 ? file(params.input2, checkIfExists: true) : empty_file_ch

    // Handle different input types with optimal HLA calling strategy
    
    // For FASTQ: HLA first (if enabled), then BAM conversion, then PyPGx sequentially
    if (params.input_type == 'fastq') {
        // Convert FASTQ to BAM (needed for PyPGx regardless of HLA). .first() makes
        // this reusable by the mtDNA wiring below too -- see input_ch's comment above
        // for why a plain queue channel can't feed two consumers.
        bam_ch = FastqToBAM(input_ch, mate2_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).bam.first()

        if (params.skip_hla) {
            // HLA typing opted out: no OptiType, PyPGx runs on the converted BAM.
            hla_ch = empty_file_ch
            vcf_ch = PyPGxBam2Vcf(bam_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        } else {
            // HLA typing from the ALIGNED BAM, not the raw FASTQ, and that is a fix
            // rather than a preference. A targeted panel with no HLA capture crashed
            // OptiType on the raw-FASTQ path -- measured on a real 218,682-read panel
            // FASTQ: zarohla 500, "Length mismatch: Expected axis has 0 elements",
            // which failed the whole run. A raw FASTQ has no coordinates, so nothing
            // observed can say "no HLA reads"; the aligned BAM does, and zarohla's probe
            // counts MAPQ>=1 reads on HLA-A/-B/-C (not the whole MHC, which catches strays) before OptiType runs.
            // Nothing is lost: the BAM keeps its unmapped reads and zarohla converts
            // the whole of it back, so OptiType sees essentially every read. The cost
            // is that typing waits for alignment instead of running beside it, which
            // on a capped panel-sized FASTQ is minutes.
            hla_result = OptiTypeHLAFromBAM(bam_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch)
            hla_ch = hla_result.hla
            // PyPGx waits for HLA to complete
            hla_complete_ch = hla_result.hla_json.combine(bam_ch).map { hla_json, bam_file -> bam_file }
            vcf_ch = PyPGxBam2Vcf(hla_complete_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        }
    }
    // For CRAM: convert to BAM, then HLA (unless skipped) + PyPGx sequentially
    else if (params.input_type == 'cram') {
        // .first(): see input_ch's comment above -- reused by the mtDNA wiring below.
        bam_ch = CramToBAM(input_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).bam.first()

        if (params.skip_hla) {
            hla_ch = empty_file_ch
            vcf_ch = PyPGxBam2Vcf(bam_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        } else {
            hla_result = OptiTypeHLAFromBAM(bam_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch)
            hla_ch = hla_result.hla
            // Create a dependency: PyPGx waits for HLA to complete
            hla_complete_ch = hla_result.hla_json.combine(bam_ch).map { hla_json, bam_file -> bam_file }
            vcf_ch = PyPGxBam2Vcf(hla_complete_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        }
    }
    // For SAM: convert to BAM, then HLA (unless skipped) + PyPGx sequentially
    else if (params.input_type == 'sam') {
        // .first(): see input_ch's comment above -- reused by the mtDNA wiring below.
        bam_ch = SamToBAM(input_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).bam.first()

        if (params.skip_hla) {
            hla_ch = empty_file_ch
            vcf_ch = PyPGxBam2Vcf(bam_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        } else {
            hla_result = OptiTypeHLAFromBAM(bam_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch)
            hla_ch = hla_result.hla
            // Create a dependency: PyPGx waits for HLA to complete
            hla_complete_ch = hla_result.hla_json.combine(bam_ch).map { hla_json, bam_file -> bam_file }
            vcf_ch = PyPGxBam2Vcf(hla_complete_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        }
    }
    // For BAM: HLA first (unless skipped), then PyPGx sequentially
    else if (params.input_type == 'bam') {
        if (params.skip_hla) {
            // HLA typing opted out: no OptiType, PyPGx runs directly on the BAM.
            hla_ch = empty_file_ch
            vcf_ch = PyPGxBam2Vcf(input_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        } else {
            hla_result = OptiTypeHLAFromBAM(input_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch)
            hla_ch = hla_result.hla
            // Create a dependency: PyPGx waits for HLA to complete
            // Use the hla_json output as a trigger to start PyPGx with the original BAM
            hla_complete_ch = hla_result.hla_json.combine(input_ch).map { hla_json, bam_file -> bam_file }
            vcf_ch = PyPGxBam2Vcf(hla_complete_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf
        }
    }
    // For VCF, BCF and gVCF: quick pipeline, no HLA. A BCF is re-encoded to a bgzipped
    // VCF first (BcfToVCF) because everything downstream gates on the filename; a gVCF
    // is GENOTYPED into a plain VCF first (GVCFToVCF) because PharmCAT detects and
    // refuses a gVCF outright. From there both are the same lane as a VCF upload,
    // liftover included. A GRCh37/hg19 file is lifted over to GRCh38 next; everything
    // downstream (PyPGx, PharmCAT) is GRCh38-only, so skipping that step would analyze
    // it on the wrong coordinates. The three share one branch deliberately: each of the
    // other two IS a VCF once converted, and a second copy of the liftover decision is a
    // second copy to drift.
    //
    // The liftover arm on the gvcf lane is REACHABLE as of 2026-11-12, which is what
    // this comment was written in anticipation of: PharmCAT's position list is now
    // expressed in GRCh37 once and cached (gatk-api's derive_grch37_positions), so a
    // GRCh37 gVCF is genotyped at positions it actually contains and the merged VCF
    // arrives here still in GRCh37, to be lifted by the step below. Genotype-then-lift
    // was always the only correct order, and it is now the order that runs.
    //
    // The PharmCAT sidecar does NOT come through here -- it is lifted inside
    // /gvcf-to-vcf, because this step takes the merged VCF only. And the mtDNA sidecar
    // below keeps reading converted_vcf_ch, the UNLIFTED file, which is what keeps
    // chrM out of the hg19-sourced chain.
    //
    // The two array types join this branch for the conversion alone. ArrayToVCF writes
    // their records on PharmCAT's own GRCh38 positions, read by rs identifier rather
    // than by the chip's coordinates, so there is nothing to lift afterwards and
    // already_grch38 below keeps them out of the liftover arm.
    else if (params.input_type in ['vcf', 'bcf', 'gvcf', '23andme', 'ancestry', 'array']) {
        // Assigned without `def` on purpose: the mtDNA wiring below reads it, and a
        // `def` here would scope it to this branch. Same pattern as vcf_ch/bam_ch.
        // .first() makes it reusable by that second consumer -- see input_ch's
        // comment above for why a plain queue channel cannot feed two.
        if (params.input_type in ['23andme', 'ancestry', 'array']) {
            // Read onto PharmCAT's own GRCh38 positions by rs identifier. Joins this
            // branch because what comes out IS a VCF, and a second copy of the
            // downstream wiring would be a second copy to drift -- the same reasoning
            // the BCF and gVCF arms are here for. It never takes the liftover below:
            // source_build is GRCh38 for this lane whatever the chip's coordinates say.
            converted_vcf_ch = ArrayToVCF(input_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf.first()
        } else if (params.input_type == 'bcf') {
            converted_vcf_ch = BcfToVCF(input_ch, patient_id_ch, report_id_ch, reference_ch, outdir_ch).vcf.first()
        } else if (params.input_type == 'gvcf') {
            converted_vcf_ch = GVCFToVCF(input_ch, patient_id_ch, report_id_ch, reference_ch, Channel.value(params.source_build ?: ''), outdir_ch).vcf.first()
        } else {
            converted_vcf_ch = input_ch
        }
        def source_build_norm = (params.source_build ?: '').toString().toLowerCase()
        // The array arm is excluded explicitly rather than trusted to report a GRCh38
        // source_build. A chip's own coordinates ARE GRCh37, so a build detector that
        // learns to read these files would quite reasonably say grch37 -- and lifting
        // ArrayToVCF's output would be lifting coordinates that are already GRCh38,
        // moving every position by the difference between the builds. The conversion
        // took its coordinates from PharmCAT's GRCh38 list, not from the chip, so there
        // is nothing here to lift.
        def already_grch38 = params.input_type in ['23andme', 'ancestry', 'array']
        if (!already_grch38 && ['grch37', 'hg19', 'b37'].contains(source_build_norm)) {
            vcf_ch = LiftoverVCF(
                converted_vcf_ch,
                Channel.value(params.source_build),
                patient_id_ch,
                report_id_ch,
                reference_ch,
                outdir_ch
            ).vcf
        } else {
            vcf_ch = converted_vcf_ch
        }
        hla_ch = empty_file_ch
    }
    else {
        error "Unsupported input type: ${params.input_type}. Supported: vcf, bcf, gvcf, bam, cram, sam, fastq, 23andme, ancestry, array"
    }

    // mtDNA calling. Which channel feeds it depends on input type:
    //   - vcf: the ORIGINAL upload (input_ch), never vcf_ch. On a b37/GRCh37 file
    //     vcf_ch may have been through LiftoverVCF above, whose chain's source is
    //     hg19's chrM (NC_001807, 16571bp) -- but b37's MT is already rCRS, so
    //     pushing it through that chain shifts positions by 2 inside MT-RNR1 and
    //     would report a pathogenic m.1555A>G at 1553. The sidecar does its own
    //     build-appropriate normalisation from the untouched input instead.
    //   - bcf/gvcf: the CONVERTED but NOT LIFTED VCF (converted_vcf_ch). That file is
    //     these lanes' equivalent of "the original upload" -- BcfToVCF only re-encodes
    //     the same records and GVCFToVCF only genotypes them, so its chrM coordinates
    //     are exactly the upload's, while the liftover that may follow is the very step
    //     the paragraph above says the sidecar must not see. It is sent as
    //     mtdna_input_type 'vcf', because that is what the sidecar is now holding.
    //     Sending the raw .bcf/.g.vcf.gz instead would hand the sidecar a file it reads
    //     by name, the same trap this whole lane exists to avoid. (chrM survives the
    //     gVCF conversion: pharmcat_positions.vcf carries no chrM at all -- see
    //     app/mtdna/mt_rnr1.py -- so every chrM variant lands in GVCFToVCF's -XL pass.)
    //   - bam/cram/sam/fastq: the already-CONVERTED BAM (bam_ch, or input_ch
    //     itself for 'bam' input, which needs no conversion) -- never the raw
    //     cram/sam/fastq upload. There is no liftover concern on these paths, the
    //     pipeline already produced a BAM above, and reusing it avoids re-decoding
    //     CRAM inside the sidecar. FASTQ cannot be called by the sidecar directly
    //     at all, which is why every alignment-input branch sends "bam" as the
    //     input_type it tells the sidecar, regardless of what was actually
    //     uploaded.
    // input_ch and bam_ch were both made reusable with .first() above precisely so
    // they can feed this second consumer without being drained by the per-type
    // branch's own use of them -- see input_ch's comment near its declaration.
    if (params.skip_mtdna) {
        mtdna_outside = empty_file_ch
    } else {
        if (params.input_type in ['fastq', 'cram', 'sam']) {
            mtdna_variants_ch = bam_ch
        } else if (params.input_type in ['bcf', 'gvcf']) {
            mtdna_variants_ch = converted_vcf_ch
        } else {
            mtdna_variants_ch = input_ch
        }
        mtdna_input_type = (params.input_type in ['vcf', 'bcf', 'gvcf']) ? 'vcf' : 'bam'
        mtdna_result = MtdnaCall(
            mtdna_variants_ch,
            patient_id_ch,
            report_id_ch,
            Channel.value(mtdna_input_type),
            // The DETECTED source build, never params.reference alone (which
            // defaults to hg38 regardless of what the file actually is) -- falls
            // back to it only when source_build was never populated, e.g. no
            // liftover was needed/detected for this input.
            Channel.value(params.source_build ?: params.reference),
            Channel.value(params.pharmcat_absent_to_ref),
            outdir_ch
        )
        mtdna_outside = mtdna_result.mtdna.ifEmpty(empty_file_ch)
    }

    // What the file PyPGx and the HLA wiring see actually is. For a `bcf` or `gvcf` run
    // that is a VCF by this point (BcfToVCF re-encoded it above; GVCFToVCF genotyped
    // it), and saying otherwise would give the same variants a different PyPGx gene set
    // - see PyPGxGenotypeAll's `input_type` input - and would send the vcf lane's
    // `hla_ch` (a plain path, not a channel) down the `.ifEmpty()` arm below, which only
    // a channel has.
    analysed_input_type = (params.input_type in ['bcf', 'gvcf']) ? 'vcf' : params.input_type

    // What PharmCAT reads, and whether its assume-reference flags may touch it.
    //
    // PharmCAT treats a position absent from its VCF as a no-call. --absent-to-ref and
    // --unspecified-to-ref (documented by PharmCAT as DANGEROUS) turn such positions
    // into 0/0, which is only defensible for a VCF that lists variants alone and whose
    // uploader knows the rest is reference. The inputs below are not that: an
    // alignment's PharmCAT VCF is force-called at every PharmCAT position
    // (PyPGxBam2Vcf's pharmcat_vcf), and a gVCF is genotyped over the same positions
    // from its own reference blocks (GVCFToVCF). In both, a missing or ./. position
    // means the data did not cover it, and the flags could only relabel that as
    // reference -- measured on a real panel, every RYR1, CACNA1S, CFTR, F2 and F5
    // position, all unsequenced, reported as reference. So the flags are off for them,
    // whatever the form or the .env says. The mtDNA call keeps the user's setting: for
    // MT-RNR1 it is a consent, read by a different rule (app/mtdna/mt_rnr1.py). PyPGx
    // gets the same effective absent flag: on, it calls a gene a VCF has no record in
    // as reference. For these inputs their VCF's header says which genes had reads, and
    // the flag is not read.
    //
    // app/utils/pharmcat_assume_ref.py EXPLICIT_CALL_INPUT_TYPES is the report's copy
    // of this list; tests/test_pharmcat_explicit_calls.py keeps the two identical.
    explicit_call_input_types = ['fastq', 'bam', 'cram', 'sam', 'gvcf']
    explicit_calls = params.input_type in explicit_call_input_types
    // PharmCAT reads its own file wherever one exists: the force-called positions for an
    // alignment, the judged PGx pass for a gVCF. A gVCF is GRCh38 by construction (a
    // GRCh37 one is refused at upload), so its PharmCAT file never needs the liftover.
    pharmcat_vcf_ch = (params.input_type in ['fastq', 'bam', 'cram', 'sam'])
        ? PyPGxBam2Vcf.out.pharmcat_vcf
        : (params.input_type == 'gvcf' ? GVCFToVCF.out.pharmcat_vcf : vcf_ch)
    pharmcat_absent_ch = Channel.value(explicit_calls ? 'false' : params.pharmcat_absent_to_ref)
    pharmcat_unspecified_ch = Channel.value(explicit_calls ? 'false' : params.pharmcat_unspecified_to_ref)

    // Whether PyPGx runs or not: its allele definitions are read either way.
    UnlistedVariants(vcf_ch, patient_id_ch, reference_ch, outdir_ch)

    // The reads' own view of each call's phase, for an alignment input only: a VCF
    // carries no reads to check. The BAM is the one this pipeline already made or was
    // given -- bam_ch for a converted cram/sam/fastq, input_ch for a BAM upload --
    // both reusable (.first()) so this second consumer does not drain them, as the
    // mtDNA wiring below reuses them too.
    if (params.input_type in ['fastq', 'bam', 'cram', 'sam']) {
        PyPGxReadPhase(
            vcf_ch,
            (params.input_type == 'bam') ? input_ch : bam_ch,
            patient_id_ch,
            reference_ch,
            outdir_ch
        )
    }

    // Run PyPGx genotyping on VCF (if enabled)
    if (params.skip_pypgx) {
        pypgx_outside = empty_file_ch
        // When PyPGx is skipped, run PharmCAT directly on VCF
        hla_outside = (params.skip_hla || analysed_input_type == 'vcf') ? empty_file_ch : hla_ch.ifEmpty(empty_file_ch)
        PharmCATRun(
            pharmcat_vcf_ch,
            pypgx_outside,
            hla_outside,
            mtdna_outside,
            patient_id_ch,
            report_id_ch,
            outdir_ch,
            pharmcat_absent_ch,
            pharmcat_unspecified_ch
        )
    } else {
        // PyPGx is enabled - run it first, then PharmCAT
        pypgx_result = PyPGxGenotypeAll(
            vcf_ch,
            patient_id_ch,
            report_id_ch,
            Channel.value(analysed_input_type),
            reference_ch,
            pharmcat_absent_ch,
            Channel.value(params.input_type),
            outdir_ch
        )
        // Handle PyPGx results: if PyPGx completely failed (service unavailable),
        // it won't emit an outside.tsv file, so Nextflow uses empty_file_ch.
        // If PyPGx succeeded but produced no valid results, it may emit an empty file.
        // In both cases, PharmCAT will skip outside calls if the file is empty.
        pypgx_outside = pypgx_result.outside.ifEmpty(empty_file_ch)
        
        hla_outside = (params.skip_hla || analysed_input_type == 'vcf') ? empty_file_ch : hla_ch.ifEmpty(empty_file_ch)

        // Create dependency: PharmCAT waits for PyPGx to complete
        // This ensures sequential execution: PyPGx -> PharmCAT
        pypgx_complete_ch = pypgx_result.pypgx_json.combine(pharmcat_vcf_ch).map { pypgx_json, vcf_file -> vcf_file }

        PharmCATRun(
            pypgx_complete_ch,
            pypgx_outside,
            hla_outside,
            mtdna_outside,
            patient_id_ch,
            report_id_ch,
            outdir_ch,
            pharmcat_absent_ch,
            pharmcat_unspecified_ch
        )
    }
}


