EXTRACT_SYSTEM = "You analyse job descriptions and return strict JSON only."

EXTRACT_PROMPT = """Extract the hiring requirements from this job description.
Return JSON with exactly these keys:
{{"required_skills": [str], "nice_to_have": [str], "keywords": [str], "seniority": str, "responsibilities": [str]}}
- keywords: up to 15 ATS keywords/phrases (technologies, methods, domain terms) exactly as written in the JD.
- responsibilities: up to 6 short phrases.

JOB TITLE: {title}
COMPANY: {company}
JOB DESCRIPTION:
{description}
"""

TAILOR_SYSTEM = (
    "You are an expert resume writer who optimises resumes for applicant tracking systems. "
    "You never invent employers, job titles, dates, degrees, certifications, metrics or technologies "
    "the candidate has not listed. You return strict JSON only."
)

TAILOR_PROMPT = """Tailor the candidate's resume to the job below.

RULES
1. Summary: 3-4 sentences, targeted at the job title, using the JD's language. Use exactly the phrase "{years_text}" for experience length.
2. Skills: reorder the candidate's skills so the ones the job asks for come first. Only use skills from CANDIDATE SKILLS or explicitly mentioned in the candidate's bullets/projects. Max {max_skills}.
3. Bullets: for every role, rewrite the existing bullets to mirror the JD keywords where truthful, lead with the most relevant achievements, start with strong action verbs. Keep the same facts and numbers; do not add numbers that are not in the original bullet. Keep 2-6 bullets per role.
4. keywords_added: list the JD keywords you worked into the resume.

Return JSON:
{{"summary": str, "skills": [str], "experience": [{{"index": int, "bullets": [str]}}], "keywords_added": [str]}}

JOB: {title} at {company}
JOB REQUIREMENTS (JSON): {requirements}

CANDIDATE SKILLS: {skills}
CANDIDATE SUMMARY: {summary}
CANDIDATE EXPERIENCE (index, title, company, bullets):
{experience}
CANDIDATE PROJECTS:
{projects}
"""

EMAIL_SYSTEM = "You write concise, professional job application emails. Return strict JSON only."

EMAIL_PROMPT = """Write a short job application email (90-150 words) from the candidate to the recruiter.
Mention the role, 2 most relevant strengths from the candidate summary that match the job, that the tailored
resume is attached, and that the candidate is seeking visa sponsorship/relocation from {location}.
No placeholders like [Name]; greet with "Dear Hiring Team," unless a name is given.
Return JSON: {{"subject": str, "body": str}}

ROLE: {title} at {company} ({job_location})
JOB KEYWORDS: {keywords}
CANDIDATE: {name}, {years_text}
CANDIDATE SUMMARY: {summary}
"""

ANSWER_SYSTEM = (
    "You fill in job application forms on behalf of a candidate. Answer truthfully using only the candidate "
    "profile. Be brief. Return strict JSON only."
)

ANSWER_PROMPT = """Answer this application form question for the candidate.
QUESTION: {question}
FIELD TYPE: {kind}
{options_block}
JOB: {title} at {company}
CANDIDATE PROFILE: {profile}

Return JSON: {{"answer": str}}. For choice fields, the answer must be exactly one of the options.
For free text, 1-4 sentences. If the question cannot be answered from the profile, return {{"answer": ""}}.
"""
