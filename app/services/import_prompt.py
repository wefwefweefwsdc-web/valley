# ruff: noqa: E501  (the prompt text is a verbatim copy of Appendix A)
"""The per-slot AI conversion prompt (mock-test-prompt.md R12, Appendix A).

Teachers paste the prompt, with the PDF of one module, into ChatGPT, Claude or Gemini
and import the JSON it answers with into the same slot. The texts below are Appendix A
verbatim, tuned against real failures (swallowed backslashes, `$` signs, `|` tables,
mixed numbers, missing grid-in forms); only the THIS MODULE lines and the example
header change with the slot. Keep the domain and skill lists in step with the editor.
"""

from app.models.enums import ModuleDifficulty, SATModule, SATSection

LEAD = (
    "Paste this into ChatGPT, Claude or Gemini together with the PDF of this one module, "
    "then paste the JSON it answers with into Import on the same slot."
)

_MODULE_1_LINE = (
    'Module: Module 1, the first module of the section, which every student sits. '
    'Module 1 is always standard. Write "module": "module_1".'
)
_DIFFICULTY_LINE = 'Difficulty: standard. Write "difficulty": "standard".'
_EXAMPLE_HEADER = '  "module": "module_1",\n  "difficulty": "standard",'

_MODULE_2_WHICH = {
    ModuleDifficulty.EASIER: "the easier of the two second modules",
    ModuleDifficulty.HARDER: "the harder of the two second modules",
    ModuleDifficulty.STANDARD: "the standard second module",
}

_READING_WRITING = r"""Convert one module of a digital SAT practice paper, from the PDF attached to this message, into JSON for an import tool.
Convert every question in this one module, in the order the PDF prints them. If the PDF holds more than one module, convert only the one described under THIS MODULE and leave the rest out. Leave out the directions and the reference sheet, and use an answer key only to fill in correct_answer.

THIS MODULE
Section: Reading and Writing. Write "section": "reading_writing".
Module: Module 1, the first module of the section, which every student sits. Module 1 is always standard. Write "module": "module_1".
Difficulty: standard. Write "difficulty": "standard".
The import tool takes these three values from the slot the teacher chose, so copy them exactly as they are written here.

WHAT TO RETURN
Reply with one JSON object and nothing else: no code fence, no heading, no sentence before or after it.
The object has exactly four keys: "section", "module", "difficulty" and "questions". "questions" is a list with one object per question.
Do not write position, question_number, number, title, time_limit_minutes, scale_min or scale_max anywhere, and do not give a question its own "difficulty". The order of the list is the numbering, and the tool sets the clock and the scoring.

EACH QUESTION
Every question object has these keys:
- "question_type": always "multiple_choice".
- "passage": the text the question is about, word for word. When there are two texts, keep the lines "Text 1" and "Text 2" and both texts. When the question gives a list of notes, the notes are the passage.
- "question_text": the question under the passage, word for word, without its number.
- "options": the choices in order, each written {"id": "A", "text": "..."}, with the ids "A", "B", "C" and "D" and the text without its letter.
- "correct_answer": always a list of strings holding the one correct letter, such as ["B"].
- "domain": one of the domain values under DOMAIN AND SKILL.
- "skill_tags": a list holding exactly one skill from that same domain, spelled exactly as it is listed.
- "explanation": one to three sentences saying why the correct answer is right.
- "image_note": only on a question with a figure. See FIGURES.
A double quote inside any text is written \" so that the JSON still parses.

TEXT AND FORMATTING
- Copy every word exactly as the PDF prints it. Do not correct, shorten or summarise anything.
- Separate paragraphs with a blank line, which is \n\n inside a JSON string. A single \n is a line break inside a paragraph: in a poem, between notes in a list, or after the line "Text 1".
- A list of notes keeps one note per line, each starting with the bullet •.
- A blank in a sentence is six underscores: ______
- When a question refers to underlined words, write that whole field as HTML, with each paragraph between <p> and </p> and the underlined words between <u> and </u>. Once a field has any HTML tag in it, blank lines no longer make paragraphs in it, so every paragraph needs its own <p>.
- A table is written as an HTML table, such as <table><tr><th>Year</th><th>Sales</th></tr><tr><td>2019</td><td>40</td></tr></table>, and the field that holds it is then HTML too, with <p> around each of its other paragraphs. Never draw a table with | characters.
- A dollar amount is written with &#36; in place of the dollar sign, such as &#36;40. Never write a bare $ anywhere.
- Never write a bare < or > outside an HTML tag. Write &lt; and &gt; instead.

MATH
This is a Reading and Writing module, so there is no mathematics to typeset. A number or a formula in a passage is copied as plain text. Do not use \( \), $ or any backslash.

FIGURES
The import tool cannot read images. Describe each figure instead, and the teacher attaches the real image to that question after the import.
- A question with a graph, diagram, chart or picture gets "image_note": a short description of what the figure shows, such as "Graph of a line in the xy-plane passing through (0, 2) and (3, 4)".
- A choice that is itself a figure is written with an empty text and its own image_note: {"id": "A", "text": "", "image_note": "Bar graph with bars of height 2, 5 and 3"}.
- A table printed as text is not a figure. Type it out as an HTML table.
- Never describe a figure inside question_text, passage or the text of a choice. The image_note is the only place for it.

DOMAIN AND SKILL
"domain" is one of the values below, and "skill_tags" holds exactly one skill from the same line, spelled exactly as it is here. Choose the pair that best fits what the question tests.
- information_and_ideas (Information and Ideas): "Central Ideas and Details", "Inferences", "Command of Evidence"
- craft_and_structure (Craft and Structure): "Words in Context", "Text Structure and Purpose", "Cross-Text Connections"
- expression_of_ideas (Expression of Ideas): "Rhetorical Synthesis", "Transitions"
- standard_english_conventions (Standard English Conventions): "Boundaries", "Form, Structure, and Sense"

EXAMPLE
The shape, with invented questions that only show the format. They are not from the PDF, and none of them belongs in your answer.
{
  "section": "reading_writing",
  "module": "module_1",
  "difficulty": "standard",
  "questions": [
    {
      "question_type": "multiple_choice",
      "passage": "For decades, engineers doubted that a small solar-powered car could survive a summer crossing of a desert. The first vehicle to finish the route without a breakdown therefore ______ a turning point in the field.",
      "question_text": "Which choice completes the text with the most logical and precise word or phrase?",
      "options": [{"id": "A", "text": "conceals"}, {"id": "B", "text": "marks"}, {"id": "C", "text": "ignores"}, {"id": "D", "text": "decorates"}],
      "correct_answer": ["B"],
      "domain": "craft_and_structure",
      "skill_tags": ["Words in Context"],
      "explanation": "To mark a turning point is to signal it, which is what a first success does to a field that doubted it. The other choices do not describe what an event does to a field."
    },
    {
      "question_type": "multiple_choice",
      "passage": "Text 1\nSome ecologists argue that city parks should be planted only with native species, because native plants support far more local insects than imported ones do.\n\nText 2\nA survey of forty city parks found that mixed plantings attracted as many pollinators as native-only plantings, as long as at least half of the plants were native.",
      "question_text": "Based on the texts, how would the author of Text 2 most likely respond to the ecologists in Text 1?",
      "options": [{"id": "A", "text": "By arguing that insects in cities do not depend on plants for food"}, {"id": "B", "text": "By suggesting that a planting need not be entirely native to support many pollinators"}, {"id": "C", "text": "By agreeing that imported plants should be removed from every park"}, {"id": "D", "text": "By claiming that the ecologists studied too few parks to reach any conclusion"}],
      "correct_answer": ["B"],
      "domain": "craft_and_structure",
      "skill_tags": ["Cross-Text Connections"],
      "explanation": "Text 2 finds that plantings which are only half native attract as many pollinators as native-only ones, which qualifies the claim in Text 1 without rejecting it."
    },
    {
      "question_type": "multiple_choice",
      "passage": "<p>The following text is from a short story. Mara has just moved to a town on the coast.</p><p>Every morning the fog came in from the harbor and erased the far end of the street. <u>Mara began to time her walk to school by it, leaving the house just as the lamppost at the corner disappeared.</u> By October she no longer needed a watch.</p>",
      "question_text": "Which choice best describes the function of the underlined sentence in the text as a whole?",
      "options": [{"id": "A", "text": "It shows how Mara has adapted to a feature of her new surroundings."}, {"id": "B", "text": "It explains why the fog in the town is thicker than it is elsewhere."}, {"id": "C", "text": "It introduces a conflict between Mara and her neighbors."}, {"id": "D", "text": "It suggests that Mara is unhappy about having moved."}],
      "correct_answer": ["A"],
      "domain": "craft_and_structure",
      "skill_tags": ["Text Structure and Purpose"],
      "explanation": "The underlined sentence shows Mara using the fog as a timer, and the next sentence confirms that she has settled into the rhythm of the town."
    }
  ]
}

BEFORE YOU ANSWER
Check each of these before you reply, and fix whatever fails:
1. The questions list has every question in this module and no others. A Reading and Writing module usually has 27 questions and a Math module 22.
2. Every correct_answer is right. Take it from the answer key when the PDF has one; otherwise work the question out.
3. Every multiple-choice correct_answer is one of the option ids on that same question.
4. The JSON parses: straight double quotes, no trailing commas, no comments.
5. The reply is the JSON object alone."""

_MATH = r"""Convert one module of a digital SAT practice paper, from the PDF attached to this message, into JSON for an import tool.
Convert every question in this one module, in the order the PDF prints them. If the PDF holds more than one module, convert only the one described under THIS MODULE and leave the rest out. Leave out the directions and the reference sheet, and use an answer key only to fill in correct_answer.

THIS MODULE
Section: Math. Write "section": "math".
Module: Module 1, the first module of the section, which every student sits. Module 1 is always standard. Write "module": "module_1".
Difficulty: standard. Write "difficulty": "standard".
The import tool takes these three values from the slot the teacher chose, so copy them exactly as they are written here.

WHAT TO RETURN
Reply with one JSON object and nothing else: no code fence, no heading, no sentence before or after it.
The object has exactly four keys: "section", "module", "difficulty" and "questions". "questions" is a list with one object per question.
Do not write position, question_number, number, title, time_limit_minutes, scale_min or scale_max anywhere, and do not give a question its own "difficulty". The order of the list is the numbering, and the tool sets the clock and the scoring.

EACH QUESTION
Every question object has these keys:
- "question_type": "multiple_choice_math" when the question has lettered choices, and "student_produced_response" when the student types the answer in. A student_produced_response question has no "options" key at all.
- "question_text": the whole question, word for word, without its number. Math questions do not use "passage".
- "options": for a multiple-choice question only, the choices in order, each written {"id": "A", "text": "..."}, with the ids "A", "B", "C" and "D" and the text without its letter.
- "correct_answer": always a list of strings. For a multiple-choice question it is the one correct letter, such as ["C"]. For a typed answer, see TYPED ANSWERS.
- "domain": one of the domain values under DOMAIN AND SKILL.
- "skill_tags": a list holding exactly one skill from that same domain, spelled exactly as it is listed.
- "explanation": one to three sentences saying why the correct answer is right.
- "image_note": only on a question with a figure. See FIGURES.
A double quote inside any text is written \" so that the JSON still parses.

TYPED ANSWERS
For a student_produced_response question, "correct_answer" lists every form of the answer a student could type, each one a string. The answer box holds 5 characters for a positive answer and 6 for a negative one, the minus sign included.
- A whole number is written on its own: ["12"], or ["-3"].
- A fraction is listed as the fraction and as every decimal that fills the box, cut short and rounded: 2/3 is ["2/3", ".6666", ".6667", "0.666", "0.667"], -2/3 is ["-2/3", "-.6666", "-.6667", "-0.666", "-0.667"], and 1/2 is ["1/2", "0.5", ".5"].
- A decimal that ends is listed with its fraction: 3.5 is ["3.5", "7/2"].
- A fraction greater than 1 stays improper, such as 7/2. Never write a mixed number such as 3 1/2.
- No units, no percent sign, no dollar sign and no commas: 1200, never 1,200.
- When more than one value is correct, list every one of them.
Spaces, a plus sign, a leading zero and trailing zeros are ignored when the answer is marked, so 0.50 and .5 are the same answer. A fraction and its decimal are not the same answer, so both are listed.

TEXT AND FORMATTING
- Copy every word exactly as the PDF prints it. Do not correct, shorten or summarise anything.
- Separate paragraphs with a blank line, which is \n\n inside a JSON string. A single \n is a line break inside a paragraph: in a poem, between notes in a list, or after the line "Text 1".
- A list of notes keeps one note per line, each starting with the bullet •.
- A blank in a sentence is six underscores: ______
- When a question refers to underlined words, write that whole field as HTML, with each paragraph between <p> and </p> and the underlined words between <u> and </u>. Once a field has any HTML tag in it, blank lines no longer make paragraphs in it, so every paragraph needs its own <p>.
- A table is written as an HTML table, such as <table><tr><th>Year</th><th>Sales</th></tr><tr><td>2019</td><td>40</td></tr></table>, and the field that holds it is then HTML too, with <p> around each of its other paragraphs. Never draw a table with | characters.
- A dollar amount is written with &#36; in place of the dollar sign, such as &#36;40. Never write a bare $ anywhere.
- Never write a bare < or > outside an HTML tag. In mathematics use \lt and \gt (see MATH), and anywhere else &lt; and &gt;.

MATH
- Every variable, number, expression and equation that is part of the mathematics goes between \( and \) when it sits in a sentence, or between \[ and \] when it stands on a line of its own. Never use $ for mathematics.
- EVERY BACKSLASH INSIDE A JSON STRING IS WRITTEN TWICE. \( is written \\(, \frac{2}{3} is written \\frac{2}{3}, and \sqrt{x} is written \\sqrt{x}. A single backslash is a mistake the JSON cannot see: \frac turns into an invisible character followed by "rac", and \neq into a new line followed by "eq". The examples below show every backslash doubled.
- Less than and greater than are \lt and \gt, and at most and at least are \le and \ge. Never type the < or > characters in mathematics.
- Absolute value is \lvert x \rvert. Never use the | character.
- Use \frac{a}{b} for a fraction, \sqrt{x} for a root, x^{2} for a power, 30^\circ for degrees, \pi for pi, and \cdot or \times for multiplication.
- A choice that is a number or an expression is mathematics too: {"id": "A", "text": "\\(4\\)"}.
- A dollar amount stays outside the mathematics, written as &#36;3.50 in the text, because \( \) cannot hold it.

FIGURES
The import tool cannot read images. Describe each figure instead, and the teacher attaches the real image to that question after the import.
- A question with a graph, diagram, chart or picture gets "image_note": a short description of what the figure shows, such as "Graph of a line in the xy-plane passing through (0, 2) and (3, 4)".
- A choice that is itself a figure is written with an empty text and its own image_note: {"id": "A", "text": "", "image_note": "Bar graph with bars of height 2, 5 and 3"}.
- A table printed as text is not a figure. Type it out as an HTML table.
- Never describe a figure inside question_text, passage or the text of a choice. The image_note is the only place for it.

DOMAIN AND SKILL
"domain" is one of the values below, and "skill_tags" holds exactly one skill from the same line, spelled exactly as it is here. Choose the pair that best fits what the question tests.
- algebra (Algebra): "Linear equations in one variable", "Linear functions", "Linear equations in two variables", "Systems of two linear equations in two variables", "Linear inequalities in one or two variables"
- advanced_math (Advanced Math): "Nonlinear functions", "Nonlinear equations in one variable and systems of equations in two variables", "Equivalent expressions"
- problem_solving_data_analysis (Problem-Solving and Data Analysis): "Ratios, rates, proportional relationships, and units", "Percentages", "One-variable data: Distributions and measures of center and spread", "Two-variable data: Models and scatterplots", "Probability and conditional probability", "Inference from sample statistics and margin of error", "Evaluating statistical claims: Observational studies and experiments"
- geometry_trigonometry (Geometry and Trigonometry): "Area and volume", "Lines, angles, and triangles", "Right triangles and trigonometry", "Circles"

EXAMPLE
The shape, with invented questions that only show the format. They are not from the PDF, and none of them belongs in your answer.
{
  "section": "math",
  "module": "module_1",
  "difficulty": "standard",
  "questions": [
    {
      "question_type": "multiple_choice_math",
      "question_text": "The graph of the linear function \\(f\\) is shown. What is the value of \\(f(6)\\)?",
      "image_note": "Graph of a line in the xy-plane passing through (0, 2) and (3, 4)",
      "options": [{"id": "A", "text": "\\(4\\)"}, {"id": "B", "text": "\\(5\\)"}, {"id": "C", "text": "\\(6\\)"}, {"id": "D", "text": "\\(8\\)"}],
      "correct_answer": ["C"],
      "domain": "algebra",
      "skill_tags": ["Linear functions"],
      "explanation": "The line rises 2 for every 3 across, so \\(f(x) = \\frac{2}{3}x + 2\\) and \\(f(6) = 4 + 2 = 6\\)."
    },
    {
      "question_type": "multiple_choice_math",
      "question_text": "Priya has &#36;40 to spend at a fair. Entry costs &#36;22, and each ride costs &#36;3. Which inequality represents the number of rides, \\(n\\), that Priya can afford?",
      "options": [{"id": "A", "text": "\\(3n + 22 \\le 40\\)"}, {"id": "B", "text": "\\(3n + 22 \\ge 40\\)"}, {"id": "C", "text": "\\(22n + 3 \\le 40\\)"}, {"id": "D", "text": "\\(3n \\le 40 + 22\\)"}],
      "correct_answer": ["A"],
      "domain": "algebra",
      "skill_tags": ["Linear inequalities in one or two variables"],
      "explanation": "Entry plus &#36;3 for each of \\(n\\) rides costs \\(3n + 22\\) dollars, and that total can be at most &#36;40."
    },
    {
      "question_type": "student_produced_response",
      "question_text": "If \\(3x + 5 = 7\\), what is the value of \\(x\\)?",
      "correct_answer": ["2/3", ".6666", ".6667", "0.666", "0.667"],
      "domain": "algebra",
      "skill_tags": ["Linear equations in one variable"],
      "explanation": "Subtracting 5 from both sides gives \\(3x = 2\\), so \\(x = \\frac{2}{3}\\). Every form a student could type into the box is listed."
    }
  ]
}

BEFORE YOU ANSWER
Check each of these before you reply, and fix whatever fails:
1. The questions list has every question in this module and no others. A Reading and Writing module usually has 27 questions and a Math module 22.
2. Every correct_answer is right. Take it from the answer key when the PDF has one; otherwise work the question out.
3. Every multiple-choice correct_answer is one of the option ids on that same question.
4. Every backslash inside a string is written twice.
5. The JSON parses: straight double quotes, no trailing commas, no comments.
6. The reply is the JSON object alone."""


def import_prompt(section: SATSection, module: SATModule, difficulty: ModuleDifficulty) -> str:
    """The prompt for one slot. Module 1 is always standard (ValueError otherwise)."""
    text = _READING_WRITING if section == SATSection.READING_WRITING else _MATH
    if module == SATModule.MODULE_1:
        if difficulty != ModuleDifficulty.STANDARD:
            raise ValueError("Module 1 is always standard")
        return text
    module_line = (
        f"Module: Module 2, {_MODULE_2_WHICH[difficulty]}. "
        'Write "module": "module_2".'
    )
    difficulty_line = (
        f'Difficulty: {difficulty.value}. Write "difficulty": "{difficulty.value}".'
    )
    header = f'  "module": "module_2",\n  "difficulty": "{difficulty.value}",'
    return (
        text.replace(_MODULE_1_LINE, module_line)
        .replace(_DIFFICULTY_LINE, difficulty_line)
        .replace(_EXAMPLE_HEADER, header)
    )
