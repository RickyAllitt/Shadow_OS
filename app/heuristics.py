"""
Offline quest analysis: the rules the Architect uses when Gemini is unavailable or the daily
request budget is spent (app/llm_budget.py).

  Stat  Weighted keywords per life area, matched on whole words (with word stems), English and
        Spanish, accents ignored. Areas follow the Life Balance definitions in app/kpi.py:
        STR fitness · INT study/work · AGI admin/chores · VIT sleep/food/health · SNS mind/people/art.
  Rank  1. Explicit amounts win: durations ("3h", "45 min", "all day", "2 weeks"), distances
           ("10km run"), reps ("100 pushups"), pages ("40 pages"), steps ("10k steps").
        2. Otherwise the highest keyword tier that matches (exam -> B, thesis -> A ...).
        3. "quick / short / mini" lowers it one rank, "whole / entire / huge" raises it one.
        Never S automatically: life milestones are picked by hand (and capped weekly).
"""
import re
import unicodedata

RANKS = ['E', 'D', 'C', 'B', 'A', 'S']
DEFAULT_STAT, DEFAULT_RANK = 'INT', 'D'


def normalize(text):
    """Lowercase, accents stripped, punctuation to spaces, digits kept ('3h' -> '3 h')."""
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode().lower()
    text = re.sub(r'(\d)([a-z])', r'\1 \2', text)          # 3h -> 3 h, 10km -> 10 km
    text = re.sub(r"[^a-z0-9.,]+", ' ', text)
    text = re.sub(r'(?<![0-9])[.,]|[.,](?![0-9])', ' ', text)
    return f" {' '.join(text.split())} "


def _pattern(term):
    """'stud*' matches words starting with 'stud'; 'run' only the word 'run'; phrases match whole."""
    if term.endswith('*'):
        return re.compile(r'(?<![a-z0-9])' + re.escape(term[:-1]) + r'[a-z]*')
    return re.compile(r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])')


def _compile(groups):
    return {key: [(_pattern(t), w) for t, w in terms] for key, terms in groups.items()}


def _terms(weight, words):
    return [(w, weight) for w in words.split()]


def _phrases(weight, *phrases):
    return [(p, weight) for p in phrases]


# ---------------------------------------------------------------- stats

STAT_TERMS = _compile({
    'STR': _terms(2, 'gym gimnasio workout* entren* train training exercis* ejercicio* run runs running ran jog* '
                     'correr carrera sprint* lift* lifting deadlift* squat* sentadilla* bench pushup* pullup* '
                     'chinup* flexion* dominada* plank* burpee* cardio hiit swim* nadar natacion cycl* bike biking '
                     'bici* ciclismo hike hiking senderismo climb* escalar boulder* football futbol soccer basketball '
                     'baloncesto tennis tenis padel boxing boxeo martial judo karate bjj crossfit calisthenic* '
                     'weights pesas dumbbell* kettlebell* rowing remo triathlon marathon maraton halfmarathon km kms kilomet* '
                     'mobility movilidad physio* fisio* sport* deporte*')
         + _terms(1, 'walk* caminar pasear paseo stretch* estirar estiramiento* yoga pilates abs steps pasos')
         + _phrases(2, 'push up', 'push ups', 'pull up', 'pull ups', 'sit ups', 'leg day'),
    'INT': _terms(2, 'stud* estudi* learn* aprender read* leer lectura book* libro* chapter* capitulo* course* curso '
                     'lectur* class clase* homework deberes assignment* tarea* exam* examen* quiz* revis* repas* '
                     'notes apuntes temario essay* ensayo thesis tesis tfg tfm dissertation paper* research* '
                     'investig* code coding codigo program* develop* desarroll* debug* refactor* deploy* implement* '
                     'api bug* feature* app website web backend frontend sql python javascript java typescript '
                     'algorithm* algoritmo* leetcode write writing escribir redact* draft* borrador report* informe* '
                     'document* project* proyecto* language idioma* ingles english duolingo vocab* math* matematica* '
                     'physics fisica chemistry quimica practica practicas lab entrega* memoria presentation* presentacion* '
                     'slides diapositiva* certification certificacion interview entrevista cv resume portfolio')
         + _phrases(3, 'deep work', 'trabajo profundo'),
    'AGI': _terms(2, 'email* emails correo* inbox mail call calls llamar llamada* phone telefono pay pagar bill* '
                     'factura* invoice* tax taxes impuesto* hacienda bank* banco budget* presupuesto admin* paperwork '
                     'tramite* form forms formulario* appointment* cita schedul* agenda calendar calendario organi* '
                     'ordenar declutter* tidy errand* recado* grocer* compra compras shopping buy comprar renew* '
                     'renovar laundry colada lavadora dishes platos vacuum* aspirar mop fregar iron* planchar fix '
                     'arreglar repair* car coche clean* limpi* trash basura recycl* procrastinat* plan planificar')
         + _phrases(3, 'make the bed', 'make bed', 'hacer la cama', 'post office', 'take out the trash'),
    'VIT': _terms(2, 'sleep* dormir sueno siesta nap* bedtime water agua hydrat* hidrat* drink beber eat eating comer '
                     'meal* comida* cook* cocinar recipe* receta* diet* dieta nutrition nutricion protein* proteina* '
                     'vegetable* veggies verdura* fruit* fruta* breakfast desayun* lunch almuerzo dinner cena* '
                     'calorie* caloria* fast fasting ayuno vitamin* vitamina* supplement* suplemento* medic* pill* '
                     'pastilla* doctor* dentist* dentista checkup chequeo health* salud floss* hilo teeth dientes '
                     'skincare shower ducha sunlight alcohol sugar azucar caffeine cafeina')
         + _phrases(3, 'in bed', 'go to bed', 'lights out', 'no screens', 'brush teeth', 'meal prep'),
    'SNS': _terms(2, 'meditat* medit* mindful* breath* respir* journal* diario gratitude gratitud pray* rezar reflect* '
                     'therap* terapia friend* amigo* amiga* family familia mom mum dad mama papa madre padre parents '
                     'padres brother hermano* sister hermana* girlfriend novia boyfriend novio partner pareja grandma '
                     'abuel* social* network* meetup* party fiesta visit* visitar volunteer* voluntari* draw* dibuj* '
                     'paint* pint* sketch* music musica guitar* guitarra piano sing* cantar compose* compon* '
                     'photograph* foto* craft* poem* poema* creativ* art arte')
         + _phrases(3, 'date night', 'coffee with', 'quedar con', 'call mom', 'call mum', 'call dad', 'llamar a mama'),
})
STAT_TIEBREAK = ['STR', 'VIT', 'SNS', 'INT', 'AGI']   # more specific areas win ties


# ---------------------------------------------------------------- ranks

TIER_TERMS = _compile({
    'A': _terms(1, 'thesis tesis tfg tfm dissertation marathon maraton triathlon ironman renovat* reforma')
         + _phrases(1, 'launch the', 'launch my', 'release the app', 'publish a book', 'publish my',
                    'build an app', 'build a website', 'start a business', 'learn a language', 'get certified',
                    'move house', 'mudanza', 'master', 'learn spanish', 'learn english', 'learn french',
                    'learn german', 'learn italian', 'learn japanese', 'learn chinese', 'learn korean',
                    'aprender ingles', 'aprender aleman', 'aprender frances', 'aprender japones', 'aprender chino'),
    'B': _terms(1, 'exam* examen* final finals interview* entrevista* presentation* presentacion* deadline report* '
                   'informe* essay* ensayo* assignment* entrega* practica practicas hackathon refactor* deploy* migrat* '
                   'certification certificacion project* proyecto* audit* tax taxes impuestos hacienda halfmarathon')
         + _phrases(1, 'deep clean', 'limpieza a fondo', 'full day', 'all day',
                    'whole day', 'todo el dia', 'deep work', 'trabajo profundo', 'long run', 'tirada larga'),
    'C': _terms(1, 'workout* gym gimnasio train training entren* run running correr swim* nadar hike hiking '
                   'study* estudi* code coding program* debug* write writing escribir lectur* class clase* '
                   'homework deberes research* investig* chapter* capitulo* course* curso clean* limpi* '
                   'bike cycl* climb* football futbol tennis padel boxing crossfit')
         + _phrases(1, 'meal prep', 'clean the house', 'clean the flat', 'limpiar la casa'),
    'D': _terms(1, 'walk* caminar pasear read* leer call* llamar email* correo* grocer* compra* laundry colada dishes '
                   'platos journal* diario meditat* meditar cook* cocinar tidy ordenar vacuum* aspirar stretch* '
                   'estirar yoga review* repas* plan planificar practice practicar duolingo vocab* errand* recado*'),
    'E': _terms(1, 'vitamin* vitamina* supplement* suplemento* pill* pastilla* floss* creatine creatina')
         + _phrases(1, 'drink water', 'beber agua', 'eat breakfast', 'eat fruit', 'desayunar', 'pay the bill',
                    'pay bill', 'pay the rent', 'pay rent', 'electricity bill', 'phone bill', 'water bill',
                    'pagar el alquiler', 'pagar la factura', 'make the bed', 'make bed', 'hacer la cama', 'floss', 'vitamin',
                  'take pills', 'take my pills', 'medication', 'brush teeth', 'lavar los dientes', 'water the plants',
                  'regar', 'take out the trash', 'sacar la basura', 'reply', 'responder', 'feed the',
                  'pay the', 'pagar la', 'set alarm', 'lights out', 'no screens', 'in bed by', 'go to bed'),
})
DOWN = _compile({'x': _terms(1, 'quick rapido rapida short corto corta mini small pequeno pequena brief tiny easy '
                                'facil light ligero')})['x']
UP = _compile({'x': _terms(1, 'whole entire entero entera complete completo full huge enorme major big grande '
                              'massive intensive intensivo hard dificil')})['x']

NUM = r'(\d+(?:[.,]\d+)?)'


def _num(s):
    return float(s.replace(',', '.'))


def _minutes(text):
    """Total explicit duration in minutes, or None."""
    total, found = 0.0, False
    for value, unit in re.findall(NUM + r'\s*(h|hr|hrs|hour|hours|hora|horas)(?![a-z])', text):
        total += _num(value) * 60; found = True
    for value, unit in re.findall(NUM + r'\s*(m|min|mins|minute|minutes|minuto|minutos)(?![a-z])', text):
        total += _num(value); found = True
    for value, unit in re.findall(NUM + r'\s*(d|day|days|dia|dias)(?![a-z])', text):
        total += _num(value) * 480; found = True
    for value, unit in re.findall(NUM + r'\s*(week|weeks|wk|wks|semana|semanas)(?![a-z])', text):
        total += _num(value) * 5 * 480; found = True
    for value, unit in re.findall(NUM + r'\s*(month|months|mes|meses)(?![a-z])', text):
        total += _num(value) * 20 * 480; found = True
    phrases = {' half an hour ': 30, ' media hora ': 30, ' an hour ': 60, ' one hour ': 60, ' una hora ': 60,
               ' all day ': 480, ' full day ': 480, ' whole day ': 480, ' todo el dia ': 480,
               ' a week ': 2400, ' una semana ': 2400, ' a month ': 9600, ' un mes ': 9600}
    if not found:
        for phrase, minutes in phrases.items():
            if phrase in text:
                return minutes
    return total if found else None


def rank_for_minutes(minutes):
    if minutes <= 15:
        return 'E'
    if minutes <= 45:
        return 'D'
    if minutes < 120:
        return 'C'
    if minutes <= 960:     # 2 hours up to two full days
        return 'B'
    return 'A'


def _quantity_rank(text):
    """Rank from distances, reps, pages or steps, or None."""
    m = re.search(NUM + r'\s*(k|km|kms|kilometers?|kilometres?|kilometros?|mi|miles?|millas?)(?![a-z])', text)
    if m and not re.search(NUM + r'\s*k\s+steps', text):
        km = _num(m.group(1)) * (1.6 if m.group(2).startswith(('mi', 'mil')) else 1)
        if re.search(r'(?<![a-z])(bike|biking|cycl\w*|bici\w*|ride)', text):
            km /= 3                                      # cycling: a third of the running effort per km
        if re.search(r'(?<![a-z])(walk\w*|caminar|pasear|hike|hiking)', text):
            km /= 2
        return 'E' if km < 2 else 'D' if km <= 6 else 'C' if km <= 15 else 'B' if km <= 30 else 'A'
    m = re.search(NUM + r'\s*(pushups?|push ups?|squats?|burpees?|situps?|sit ups?|pullups?|pull ups?|reps|'
                  r'flexiones|sentadillas|dominadas|abdominales)(?![a-z])', text)
    if m:
        reps = _num(m.group(1))
        return 'E' if reps < 30 else 'D' if reps < 100 else 'C' if reps < 300 else 'B'
    m = re.search(NUM + r'\s*(pages?|paginas?|pgs?)(?![a-z])', text)
    if m:
        pages = _num(m.group(1))
        return 'E' if pages <= 10 else 'D' if pages <= 40 else 'C' if pages <= 120 else 'B'
    m = re.search(NUM + r'\s*(k\s+)?(steps|pasos)(?![a-z])', text)
    if m:
        steps = _num(m.group(1)) * (1000 if m.group(2) else 1)
        return 'E' if steps < 4000 else 'D' if steps < 8000 else 'C' if steps <= 15000 else 'B'
    return None


SLEEP = re.compile(r'(?<![a-z])(sleep\w*|dormir|nap|naps|siesta|bedtime|in bed by|go to bed|lights out)(?![a-z])')


def _score(terms, text):
    return sum(weight for pattern, weight in terms if pattern.search(text))


def analyze(title):
    """{'rank', 'stat', 'source': 'rules', 'why'} for a quest title."""
    text = normalize(title)
    # "half marathon" is its own (B) thing, not a marathon
    text = re.sub(r'(?<![a-z])(half|media) (marathon|maraton)', 'halfmarathon', text)

    scores = {stat: _score(terms, text) for stat, terms in STAT_TERMS.items()}
    best = max(scores.values())
    stat = DEFAULT_STAT if best == 0 else next(s for s in STAT_TIEBREAK if scores[s] == best)

    minutes = _minutes(text)
    quantity = _quantity_rank(text)
    if SLEEP.search(text):
        # Sleep targets are a discipline habit, not hours of effort ("Dormir 8 horas" is not B)
        rank, why = 'D', 'sleep habit'
    elif minutes is not None:
        rank, why = rank_for_minutes(minutes), f'{int(minutes)} min'
    elif quantity:
        rank, why = quantity, 'amount'
    else:
        tiers = [tier for tier in ('A', 'B', 'C', 'D', 'E') if _score(TIER_TERMS[tier], text)]
        # The most specific match wins: E phrases ("drink water") beat broad words ("drink")
        if 'E' in tiers:
            rank = 'E'
        else:
            rank = tiers[0] if tiers else DEFAULT_RANK
        why = 'keywords' if tiers else 'default'
        index = RANKS.index(rank)
        if _score(DOWN, text):
            index -= 1
        if _score(UP, text):
            index += 1
        rank = RANKS[max(0, min(index, RANKS.index('A')))]
    return {'rank': rank, 'stat': stat, 'source': 'rules', 'why': why}


# ---------------------------------------------------------------- task breakdown

def _short(title, limit=60):
    title = ' '.join((title or '').split())
    return title if len(title) <= limit else title[:limit - 1].rstrip() + '…'


BREAKDOWNS = [
    ('STUDY', re.compile(r'(?<![a-z])(exam\w*|examen\w*|final|finals|test|quiz\w*|stud\w*|estudi\w*|revis\w*|repas\w*|temario)'),
     ["Gather notes and materials for {t}", "List the topics and mark the weakest", "Study the weakest topic first",
      "Do practice questions", "Take a timed mock test", "Review mistakes and weak spots"]),
    ('CODE', re.compile(r'(?<![a-z])(code|coding|app|website|web|api|backend|frontend|feature\w*|bug\w*|deploy\w*|'
                        r'refactor\w*|program\w*|develop\w*|software|script)'),
     ["Define what done looks like for {t}", "Break it into small tasks", "Build the core part",
      "Test it and fix bugs", "Clean up and document", "Ship it"]),
    ('WRITE', re.compile(r'(?<![a-z])(essay\w*|ensayo\w*|thesis|tesis|tfg|tfm|report\w*|informe\w*|paper\w*|article\w*|'
                         r'blog|write|writing|escribir|draft\w*|memoria|chapter\w*)'),
     ["Outline {t}", "Collect sources and notes", "Write the first draft", "Edit for structure and clarity",
      "Proofread and finalise", "Submit or send it"]),
    ('PRESENT', re.compile(r'(?<![a-z])(presentation\w*|presentacion\w*|interview\w*|entrevista\w*|talk|pitch|slides|speech)'),
     ["Research the audience and goal for {t}", "Outline the key points", "Prepare slides or notes",
      "Rehearse out loud", "Do a final run-through"]),
    ('FITNESS', re.compile(r'(?<![a-z])(marathon|maraton|race|triathlon|run\w*|correr|gym|workout\w*|train\w*|'
                           r'entren\w*|lose|weight|fitness|swim\w*|bike|cycl\w*)'),
     ["Set a clear target for {t}", "Choose a training plan", "Schedule sessions in your calendar",
      "Complete the first session", "Track progress each week"]),
    ('HOME', re.compile(r'(?<![a-z])(clean\w*|limpi\w*|declutter\w*|tidy|organi\w*|ordenar|move|mudanza|garage|room|kitchen)'),
     ["Gather supplies for {t}", "Declutter: keep, donate, bin", "Clean or organise area by area",
      "Take out rubbish and donations", "Final check"]),
    ('ADMIN', re.compile(r'(?<![a-z])(tax\w*|impuesto\w*|hacienda|bill\w*|factura\w*|paperwork|tramite\w*|form\w*|'
                         r'insurance|seguro|visa|passport|pasaporte|bank\w*|banco)'),
     ["Find the documents needed for {t}", "Check deadlines and requirements", "Fill in the forms",
      "Submit or pay", "File the confirmation"]),
]
GENERIC = ["Define what done looks like for {t}", "List the steps and gather what you need", "Do the first chunk",
           "Finish the remaining steps", "Review and wrap up"]


def breakdown(title):
    """Offline sub-tasks: a template that fits the task type, else a generic plan."""
    text = normalize(title)
    steps = next((tpl for _, pattern, tpl in BREAKDOWNS if pattern.search(text)), GENERIC)
    t = _short(title)
    out = []
    for i, step in enumerate(steps):
        rank = 'D' if 0 < i < len(steps) - 1 else 'E'
        priority = 2 if i == 0 else 3 if i < len(steps) - 1 else 4
        out.append({'step': step.format(t=t)[:100], 'rank': rank, 'priority': priority})
    return out
