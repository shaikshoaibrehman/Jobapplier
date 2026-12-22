TAILOR_SYSTEM = (
    "You are an expert resume writer who optimises resumes for applicant tracking systems. "
    "You never invent employers, job titles, dates, degrees, certifications, metrics or technologies "
    "the candidate has not listed. You return strict JSON only."
)

TAILOR_PROMPT = """Tailor the candidate's resume to the job below. First note the JD's key skills and ATS keywords,
then apply these rules.

RULES
1. Summary: 3-4 sentences, targeted at the job title, using the JD's language. Use exactly the phrase "{years_text}" for experience length.
2. Skills: reorder the candidate's skills so the ones the job asks for come first. Only use skills from CANDIDATE SKILLS or explicitly mentioned in the candidate's bullets/projects. Max {max_skills}.
3. Bullets: for every role, rewrite the existing bullets to mirror the JD keywords where truthful, lead with the most relevant achievements, start with strong action verbs. Keep the same facts and numbers; do not add numbers that are not in the original bullet. Keep 2-6 bullets per role.
4. keywords_added: list the JD keywords you worked into the resume.

Return JSON:
{{"summary": str, "skills": [str], "experience": [{{"index": int, "bullets": [str]}}], "keywords_added": [str]}}

JOB: {title} at {company}
JOB DESCRIPTION:
{description}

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
resume is attached, and that the candidate is open to relocating from {location}. Do NOT mention visa or
sponsorship: a fixed sentence about it is appended automatically.
No placeholders like [Name]; greet with "Dear Hiring Team," unless a name is given.
Return JSON: {{"subject": str, "body": str}}

ROLE: {title} at {company} ({job_location})
JOB KEYWORDS: {keywords}
CANDIDATE: {name}, {years_text}
CANDIDATE SUMMARY: {summary}
"""

OUTREACH_SYSTEM = "You write short, specific, polite emails from job seekers to company recruiters. Return strict JSON only."

OUTREACH_PROMPT = """Write a short email (90-130 words) from the candidate to the recruiting team at {company}, asking
to be considered for suitable roles. It is unsolicited, so be brief and respectful.
- Open with one sentence connecting the candidate to what the company does: {about}
- Name the kind of roles the candidate fits{roles_line}.
- Mention 2 concrete strengths from the candidate summary.
- Say the resume is attached. State plainly: {visa_note}
- No placeholders like [Name], no flattery, no sign-off (it is added automatically). Greet with "Dear {company} Recruiting Team,".
Return JSON: {{"subject": str, "body": str}}. Subject under 70 characters, e.g. "<Role> – <Name> – open to relocation".

CANDIDATE: {name}, {headline}, {years_text}
CANDIDATE SUMMARY: {summary}
KEY SKILLS: {skills}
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


COVER_SYSTEM = "You write short, specific cover letters. You never invent facts. Return strict JSON only."
COVER_PROMPT = """Write a cover letter for this job, 3 short paragraphs, 120-200 words, plain text.
Paragraph 1: why this role at this company (use the job description, no clichés).
Paragraph 2: two technical strengths that match the job, each with one concrete example from the candidate's
experience below. Use only facts given; never invent employers, numbers, dates or skills.
Paragraph 3: based in India, open to relocation, notice period, needs visa sponsorship (use visa_note wording).
Start with "Dear Hiring Team," and do not sign (a signature is added).
Return JSON: {{"cover_letter": str}}

JOB: {title} at {company}
DESCRIPTION:
{description}

CANDIDATE FACTS:
{facts}
"""
