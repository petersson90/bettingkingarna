from django.utils import timezone
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required, permission_required
from django.db import transaction
from django.db.models import Q, Count, Sum, Avg, Window, F, Case, When, IntegerField
from django.db.models.functions import Round, Rank, Abs
from django.forms import ValidationError
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django_ical.views import ICalFeed
from accounts.models import CustomUser
from .forms import TeamForm, GameForm, BetForm, StandingPredictionForm, TableBetForm, TeamPositionBetForm
from .models import Team, Competition, Game, Bet, StandingPrediction, StandingPredictionTeam, Standing, TeamPosition, MAX_POINTS_PER_GAME, calculate_extra_bet, calculate_extra_bet_outcomes, calculate_position_bounds, get_match_point_histories
from .probability import RANK_GROUPS, calculate_rank_probabilities, group_probabilities

from collections import defaultdict

DEADLINE_2024 = timezone.make_aware(timezone.datetime(2024, 4, 7, 11))
DEADLINE_2025 = timezone.make_aware(timezone.datetime(2025, 3, 29, 15))
DEADLINE_2026 = timezone.make_aware(timezone.datetime(2026, 4, 5, 16, 30))
DEADLINE_VM_2026 = timezone.make_aware(timezone.datetime(2026, 6, 11, 21, 00))
ALLSVENSKAN_2023 = '1,18,23,3,5,4,6,13,11,15,7,29,22,30,8,24'
TOP_SCORER_2023 = 'Isaac Kiese Thelin'
MOST_ASSISTS_2023 = 'Mikkel Rygaard Jensen'

# Create your views here.

def login_page(request):
    ''' Login page for users '''
    if request.user.is_authenticated:
        return redirect('betting:index')

    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')

        try:
            user = CustomUser.objects.get(username=username)
        except CustomUser.DoesNotExist:
            messages.error(request, 'User does not exist.')

        user = authenticate(request, username=username, password=password)

        if user is not None:
            login(request, user)
            next_url = request.GET.get('next', 'betting:index')
            return redirect(next_url)

        messages.error(request, 'Username or password does not exist')

    context = {}
    return render(request, 'betting/login.html', context)


def logout_user(request):
    ''' Logging out a user '''
    logout(request)
    return redirect('betting:index')


def team_list(request):
    ''' Listing all available teams '''
    context = {
        'team_list': Team.objects.all(),
    }

    return render(request, 'betting/team_list.html', context)


def game_list(request):
    ''' Listing all past and upcoming games in the current year '''
    current_datetime = timezone.now()

    all_games = Game.objects.select_related('competition', 'home_team', 'away_team').filter(start_time__year=current_datetime.year, competition__excluded=False).order_by('start_time')
    if request.user.is_authenticated:
        user_bets = set(Bet.objects.filter(user=request.user, game__in=all_games).values_list('game_id', flat=True))
    else:
        user_bets = set()

    past_games, todays_games, upcoming_games = [], [], []

    for game in all_games:
        game_info = {
            'game': game,
            'user_has_bet': game.id in user_bets
        }

        if game.start_time.date() == current_datetime.date():
            todays_games.append(game_info)
        elif game.start_time < current_datetime:
            past_games.insert(0, game_info)
        else:
            upcoming_games.append(game_info)

    context = {
        'past_games': past_games,
        'todays_games': todays_games,
        'upcoming_games': upcoming_games,
    }

    return render(request, 'betting/game_list.html', context)


@login_required(login_url='betting:login')
def game_details(request, game_id):
    ''' Shows details about a specific game '''
    game = get_object_or_404(Game.objects.select_related('home_team', 'away_team', 'competition').prefetch_related('bets__user'), pk=game_id)
    try:
        bet = Bet.objects.get(user=request.user, game_id=game_id)
    except Bet.DoesNotExist:
        bet = Bet(user=request.user, game_id=game_id)

    form = BetForm(instance=bet)

    if request.method == 'POST':
        form = BetForm(request.POST, instance=bet)
        if form.is_valid():
            form.save()
            return redirect('betting:detail', game_id=game_id)
        
    # Get deadlines for all users
    user_deadlines = game.get_deadlines()
    max_user_deadline = max(user_deadlines.values(), default=game.start_time)
    user_deadline = user_deadlines.get(request.user, max_user_deadline)
    user_can_submit = timezone.now() < user_deadline

    submitted_bets = {bet.user: bet for bet in game.bets.all()}

    details_per_user = {
        user: {
            'deadline': user_deadlines.get(user),
            'bet': submitted_bets.get(user, None),
            'bet_visibility': timezone.now() > user_deadlines.get(user),
        }
        for user in user_deadlines
    }

    bet_summary = {}
    for bet in game.bets.all().order_by('user__first_name').prefetch_related('user'):
        bet_summary[bet.result()] = bet_summary.get(bet.result(), []) + [bet.user.first_name]

    sorted_bet_summary = sorted(bet_summary.items(), key=lambda x: (int(x[0].split('-')[0]) - int(x[0].split('-')[1]), -int(x[0].split('-')[1])))

    messenger_bot_visibility = max_user_deadline < timezone.now()

    # Fetch last 5 games between the two teams
    last_five_games = Game.objects.filter(
        (Q(home_team=game.home_team, away_team=game.away_team) |
         Q(home_team=game.away_team, away_team=game.home_team)) &
        Q(start_time__lt=game.start_time)
    ).order_by('-start_time')[:5]

    context = {
        'game': game,
        'form': form,
        'bet_summary': sorted_bet_summary,
        'user_can_submit': user_can_submit,
        'user_deadline': user_deadline,
        'details_per_user': details_per_user,
        'messenger_bot_visibility': messenger_bot_visibility,
        'last_five_games': last_five_games,
    }
    return render(request, 'betting/game_detail.html', context)


@login_required(login_url='betting:login')
@permission_required('betting.add_game', login_url='betting:login')
def create_game(request):
    ''' Creating a game from scratch '''
    form = GameForm()

    if request.method == 'POST':
        form = GameForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('betting:index')

    context = {'form': form}
    return render(request, 'betting/base_form.html', context)


@login_required(login_url='betting:login')
@permission_required('betting.change_game', login_url='betting:login')
def update_game(request, game_id):
    ''' Update details about a specific game '''
    game = get_object_or_404(Game, pk=game_id)
    form = GameForm(instance=game)

    if request.method == 'POST':
        form = GameForm(request.POST, instance=game)
        if form.is_valid():
            form.save()
            return redirect('betting:detail', game_id=game_id)

    context = {'form': form}
    return render(request, 'betting/base_form.html', context)


@login_required(login_url='betting:login')
@permission_required('betting.add_team', login_url='betting:login')
def create_team(request):
    ''' Create a team from scratch '''
    form = TeamForm()

    if request.method == 'POST':
        form = TeamForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            return redirect('betting:list-team')

    context = {'form': form}
    return render(request, 'betting/base_form.html', context)


@login_required(login_url='betting:login')
@permission_required('betting.change_team', login_url='betting:login')
def update_team(request, team_id):
    ''' Update details about a specific team '''
    team = get_object_or_404(Team, pk=team_id)
    form = TeamForm(instance=team)

    if request.method == 'POST':
        form = TeamForm(request.POST, request.FILES, instance=team)
        if form.is_valid():
            form.save()
            return redirect('betting:list-team')

    context = {'form': form}
    return render(request, 'betting/base_form.html', context)


@login_required(login_url='betting:login')
def delete_bet(request, game_id, bet_id):
    ''' Delete a placed bet for a game '''
    bet = get_object_or_404(Bet, pk=bet_id)

    if bet.game.id != game_id:
        messages.error(request, 'The bet is not related to this game.')
        return redirect('betting:detail', game_id=game_id)

    if request.user != bet.user:
        messages.error(request, 'You are not authorized to delete someone else\'s bet.')
        return redirect('betting:detail', game_id=game_id)

    if request.method == 'POST':
        bet.delete()
        return redirect('betting:detail', game_id=game_id)

    context = {'obj': bet}
    return render(request, 'betting/delete.html', context)


def standings_list(request):
    ''' Summary of current standings in the bet '''
    # Access the selected_year from the request object
    # selected_year = request.selected_year
    current_datetime = timezone.now()
    selected_year = str(current_datetime.year)

    users_with_bets = CustomUser.objects.filter(
        bet__game__start_time__lt=current_datetime,
        bet__game__start_time__year=selected_year,
        bet__game__competition__excluded=False
    ).distinct()

    if selected_year == '2022':
        table_points = {
            1: 12,
            2: 12,
            3: 12,
            4: 14,
            5: 12,
            6: 18,
            7: 14,
            8: 14,
        }
    elif selected_year == '2023':
        competition = Competition.objects.get(pk=3)
        sort_order_list = [int(team_id) for team_id in ALLSVENSKAN_2023.split(',')]
        competition_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
    elif selected_year == '2024':
        competition = Competition.objects.get(pk=8)
        standings = Standing.objects.filter(competition=competition).prefetch_related('team_positions').latest('round')
        sort_order_list = list(standings.team_positions.values_list('team_id', flat=True).order_by('position'))
        competition_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
    elif selected_year == '2025':
        competition = Competition.objects.get(pk=13)
        standings = Standing.objects.filter(competition=competition).prefetch_related('team_positions').latest('round')
        sort_order_list = list(standings.team_positions.values_list('team_id', flat=True).order_by('position'))
        competition_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
    elif selected_year == '2026':
        competition = Competition.objects.get(pk=17)
        standings = Standing.objects.filter(competition=competition).prefetch_related('team_positions').latest('round')
        sort_order_list = list(standings.team_positions.values_list('team_id', flat=True).order_by('position'))
        competition_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))


    result = []
    for user in users_with_bets:
        user_bets = Bet.objects.select_related('game', 'game__home_team', 'game__away_team').exclude(game__home_goals__isnull=True).filter(user=user.id, game__start_time__lt=current_datetime, game__start_time__year=selected_year, game__competition__excluded=False)
        # print(user_bets)
        points = 0
        goal_diff = 0
        goals_scored_diff = 0
        for bet in user_bets:
            points += bet.points
            if bet.game.home_team.id == 1:
                goal_diff += (bet.home_goals - bet.away_goals) - (bet.game.home_goals - bet.game.away_goals)
                goals_scored_diff += bet.home_goals - bet.game.home_goals
            else:
                goal_diff += (bet.away_goals - bet.home_goals) - (bet.game.away_goals - bet.game.home_goals)
                goals_scored_diff += bet.away_goals - bet.game.away_goals

        if selected_year == '2022':
            user_table_points = table_points.get(user.id, 0)
            user_top_scorer = 'N/A'
            user_most_assists = 'N/A'
        elif selected_year == '2024':
            user_standing_prediction = StandingPrediction.objects.get(user=user.id, competition=competition)
            user_table_points = user_standing_prediction.calculate_points(standings, 4, 6, 2)
            user_top_scorer = user_standing_prediction.top_scorer
            user_most_assists = user_standing_prediction.most_assists
        else:
            user_table_points = 0
            try:
                user_standing_prediction = StandingPrediction.objects.select_related('user').prefetch_related('team_positions__team').get(user=user.id, competition=competition)
                teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in user_standing_prediction.team_positions.all()]
                user_top_scorer = user_standing_prediction.top_scorer
                user_most_assists = user_standing_prediction.most_assists
                user_most_points = user_standing_prediction.most_points
                user_clean_sheets = user_standing_prediction.clean_sheets
                bet_points = []
                for position, team in teams:
                    diff = position - competition_standings.index(team) - 1
                    bet_points.append(-abs(diff))
                user_table_points = sum(bet_points)
            except StandingPrediction.DoesNotExist:
                user_top_scorer = 'N/A'
                user_most_assists = 'N/A'
                user_most_points = 'N/A'
                user_clean_sheets = 'N/A'

        result.append({
            'user': user,
            'points': points,
            'table_points': user_table_points,
            'top_scorer': user_top_scorer,
            'most_assists': user_most_assists,
            'most_points': user_most_points,
            'clean_sheets': user_clean_sheets,
            'goal_diff': goal_diff,
            'goals_scored_diff': goals_scored_diff,
        })

    max_total = 0
    top_scorer_list = []
    most_assists_list = []
    most_points_list = []
    clean_sheets = []
    if selected_year == '2023':
        top_scorer_list = TOP_SCORER_2023
        most_assists_list = MOST_ASSISTS_2023
    elif selected_year in ('2024', '2025'):
        top_scorer_list = standings.top_scorer
        most_assists_list = standings.most_assists
    elif selected_year in ('2026'):
        most_points_list = standings.most_points
        clean_sheets = standings.clean_sheets

    for row in result:
        row['extra_bet'] = 0
        top_scorers = row['top_scorer'].split(', ')
        top_assists = row['most_assists'].split(', ')
        most_points = row['most_points'].split(', ')
        user_clean_sheets = row['clean_sheets']

        for top_scorer in top_scorers:
            if top_scorer in top_scorer_list:
                row['extra_bet'] += 6
        for most_assist in top_assists:
            if most_assist in most_assists_list:
                row['extra_bet'] += 6
        for most_point in most_points:
            if most_point in most_points_list:
                row['extra_bet'] += 6
        
        row['extra_bet'] += -abs(clean_sheets - user_clean_sheets) if clean_sheets and user_clean_sheets != 'N/A' else 0

        total_points = row['points'] + row['table_points'] + row['extra_bet']
        row['total_points'] = total_points
        if total_points > max_total:
            max_total = total_points

    for row in result:
        row['order'] = ((max_total - row['total_points']) * 100 + abs(row['goal_diff'])) * 100 + abs(row['goals_scored_diff'])

    result.sort(key=lambda x: x['order'])

    if selected_year == '2022':
        prizes = {
            '1': 'Matchtröja',
            '2': '',
            '3-6': 'Betala för ovanstående',
            '7-8': 'Betala för ovanstående och arrangera fest',
        }
    else:
        prizes = {
            '1': 'Årskort',
            '2': 'Halsduk (eller motsvarande belopp i MFF-shopen)',
            '3': '',
            '4-7': 'Betala för ovanstående',
            '8-10': 'Betala för ovanstående och arrangera fest',
        }

    count, rank = 0, 0
    previous = None
    for row in result:
        current_value = row['order']
        count += 1
        if current_value != previous:
            rank += count
            previous = current_value
            count = 0
        row['rank'] = rank


    context = {'result': result, 'prizes': prizes, 'selected_year': selected_year}
    return render(request, 'betting/standings.html', context)


def position_forecast(request):
    ''' Points per type (match, table, extra) and the best/worst final pool position
    each user could still reach this season.

    Every point type is shown as {'current', 'lowest', 'highest'}:
    - match: points so far, plus up to 6 per remaining game
    - table: static for now (current value both as lowest and highest)
    - extra: the range over all outcomes of most points and clean sheets
    The position range uses the joint extra-bet outcomes, so users with the same bet
    always score the same. This is a simple bound (phase 1), not a probability.
    '''
    current_datetime = timezone.now()
    selected_year = str(current_datetime.year)

    competition = Competition.objects.filter(name='Allsvenskan', season=selected_year, excluded=False).first()

    result = []
    probability_rows = []
    remaining_games = 0
    if competition is not None and Game.objects.filter(competition=competition).exists():
        remaining_games = Game.objects.filter(competition=competition, start_time__gt=current_datetime).count()

        # The leaderboard as of right now. An unsaved game starting now is used so that every
        # game played so far counts, also the last one of the season.
        current_standing = Game(competition=competition, start_time=current_datetime).get_leaderboard()

        latest_standing = Standing.objects.filter(competition=competition).order_by('-created').first()
        current_clean_sheets = latest_standing.clean_sheets if latest_standing else None
        predictions = {p.user_id: p for p in StandingPrediction.objects.filter(competition=competition)}

        extra_predictions = {}
        for row in current_standing:
            prediction = predictions.get(row['user'].id)
            extra_predictions[row['user']] = (
                prediction.most_points if prediction else '',
                prediction.clean_sheets if prediction else None,
            )
        extra_outcomes = calculate_extra_bet_outcomes(extra_predictions, current_clean_sheets, remaining_games)

        max_match_points = MAX_POINTS_PER_GAME * remaining_games
        base_points = {row['user']: row['game_points'] + row['table_points'] for row in current_standing}
        bounds = calculate_position_bounds(base_points, extra_outcomes, max_match_points)

        for row in current_standing:
            user = row['user']
            match = {
                'current': row['game_points'],
                'lowest': row['game_points'],
                'highest': row['game_points'] + max_match_points,
            }
            table = {
                'current': row['table_points'],
                'lowest': row['table_points'],
                'highest': row['table_points'],
            }
            # The current extra is worked out with the same function as the range (not taken
            # from the live leaderboard), so it always lies inside the range.
            extra = {
                'current': calculate_extra_bet(
                    *extra_predictions[user],
                    latest_standing.most_points if latest_standing else '',
                    current_clean_sheets,
                ),
                'lowest': min(outcome[user] for outcome in extra_outcomes),
                'highest': max(outcome[user] for outcome in extra_outcomes),
            }
            total = {
                'current': match['current'] + table['current'] + extra['current'],
                'lowest': match['lowest'] + table['lowest'] + extra['lowest'],
                'highest': match['highest'] + table['highest'] + extra['highest'],
            }
            result.append({
                'user': user,
                'current_position': row['position'],
                'match': match,
                'table': table,
                'extra': extra,
                'total': total,
                'best_rank': bounds[user]['best_rank'],
                'worst_rank': bounds[user]['worst_rank'],
            })
        result.sort(key=lambda x: x['current_position'])

        # Phase 2: chance of each final position, from remaining match points only (table and
        # extra points as they are today). Each user draws from their own points per game.
        if remaining_games > 0:
            histories_by_id = get_match_point_histories([row['user'].id for row in current_standing], selected_year, current_datetime)
            histories = {row['user']: histories_by_id[row['user'].id] for row in current_standing}
            totals_today = {row['user']: row['total']['current'] for row in result}
            probabilities = calculate_rank_probabilities(totals_today, histories, remaining_games)
            for row in result:
                chances = probabilities[row['user']]
                probability_rows.append({
                    'user': row['user'],
                    'current_position': row['current_position'],
                    'expected_rank': chances['expected_rank'],
                    'cells': [
                        {'percent': round(p * 100), 'alpha': f'{p * 0.7:.2f}'}
                        for p in chances['rank_probabilities']
                    ],
                    'groups': [
                        {'percent': round(p * 100), 'alpha': f'{p * 0.7:.2f}'}
                        for p in group_probabilities(chances['rank_probabilities'])
                    ],
                })

    context = {
        'result': result,
        'probability_rows': probability_rows,
        'rank_numbers': list(range(1, len(probability_rows) + 1)),
        'rank_groups': [{'label': label, 'description': description} for label, description, _, _ in RANK_GROUPS],
        'remaining_games': remaining_games,
        'selected_year': selected_year,
    }
    return render(request, 'betting/position_forecast.html', context)


@login_required(login_url='betting:login')
def standing_prediction(request, competition_id):
    ''' Show bet for current user for a specific competition standings '''
    competition = get_object_or_404(Competition, pk=competition_id)
    teams = []
    top_scorer = ''
    most_assists = ''

    try:
        standing_predictions = StandingPrediction.objects.get(user=request.user, competition=competition)
        form_data = {'user': request.user, 'competition': competition}
        for i, team_id in enumerate(standing_predictions.standing.split(',')):
            form_data[f'position_{i+1}'] = Team.objects.get(pk=team_id)
        # print(form_data)
        teams = [Team.objects.get(pk=team_id) for team_id in standing_predictions.standing.split(',')]
        if competition_id == 3:
            current_standings = [Team.objects.get(pk=team_id) for team_id in ALLSVENSKAN_2023.split(',')]
        else:
            current_standings = []

        bet_results = []
        total_points = 0
        for position, team in enumerate(teams):
            actual_pos = current_standings.index(team)
            diff = position - actual_pos
            points = -abs(diff)
            bet_results.append({
                'team': team,
                'prediction': position,
                'actual_pos': actual_pos + 1,
                'diff': diff,
                'points': points
            })
            total_points += points

        top_scorer = standing_predictions.top_scorer
        most_assists = standing_predictions.most_assists

    except StandingPrediction.DoesNotExist:
        standing_predictions = StandingPrediction(user=request.user, competition=competition)

    if request.method == 'POST':
        form = StandingPredictionForm(request.POST, competition=competition)
        if form.is_valid():
            prediction = form.save(commit=False)
            prediction.user = request.user
            prediction.competition = competition
            position_list = [form.cleaned_data[f'position_{i}'] for i in range(1, competition.teams.count() + 1)]
            selected_teams = []
            for team in position_list:
                if team not in selected_teams:
                    selected_teams.append(team)
            if len(position_list) != len(selected_teams):
                # print('Wrong number of unique teams')
                raise ValidationError('Standing prediction must include all teams in the competition.')
            if len(position_list) != competition.teams.count():
                # print('Wrong number of teams in competition')
                raise ValidationError('Each team must be selected only once in the standing prediction.')
            prediction.standing = ','.join(position_list)
            prediction.save()
            return redirect('betting:standing-prediction', competition_id)
    else:
        form = StandingPredictionForm(competition=competition)
    return render(request, 'betting/standing_prediction.html', {'form': form, 'competition': competition, 'teams': teams, 'bet_results': bet_results, 'top_scorer': top_scorer, 'most_assists': most_assists})


def standing_predictions_list(request, competition_id):
    ''' Show all bets regarding the current standings for a specific competition '''
    competition = get_object_or_404(Competition.objects.prefetch_related('teams'), pk=competition_id)

    all_standing_predictions = StandingPrediction.objects.select_related('user').prefetch_related('team_positions__team').filter(competition=competition).order_by('user__first_name')

    if competition_id == 3:
        sort_order_list = [int(team_id) for team_id in ALLSVENSKAN_2023.split(',')]
        current_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
        top_scorer = TOP_SCORER_2023
        most_assists = MOST_ASSISTS_2023
    else:
        current_standings = []
        top_scorer = ''
        most_assists = ''

    standing_predictions = []
    for standing_prediction in all_standing_predictions:
        teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in standing_prediction.team_positions.all()]
        user_top_scorer = standing_prediction.top_scorer
        user_most_assists = standing_prediction.most_assists

        bet_points = []
        for position, team in teams:
            diff = position - current_standings.index(team) - 1
            bet_points.append(-abs(diff))
        points = sum(bet_points)

        standing_predictions.append({
            'user': standing_prediction.user,
            'teams': teams,
            'bet_points': bet_points,
            'points': points,
            'top_scorer': user_top_scorer,
            'most_assists': user_most_assists
        })

    teams = []
    for i, team in enumerate(current_standings):
        teams.append([((i+1, team), 0)])
        for row in standing_predictions:
            teams[i].append((row['teams'][i], row['bet_points'][i]))

    # context = {'result_2022': result_2022, 'current_standings': current_standings, 'prizes_8': prizes_8, 'prizes_10': prizes_10}
    context = {'competition': competition, 'standing_predictions': standing_predictions, 'teams': teams, 'top_scorer': top_scorer, 'most_assists': most_assists}
    return render(request, 'betting/standing_prediction_list.html', context)


def standing_predictions_suggestion(request, competition_id):
    ''' Suggested rules for the 2024 bet '''
    current_datetime = timezone.now()

    competition = get_object_or_404(Competition.objects.prefetch_related('teams'), pk=competition_id)

    all_standing_predictions = StandingPrediction.objects.select_related('user').prefetch_related('team_positions').filter(competition=competition).order_by('user__first_name')

    TOP_BOTTOM = 4
    POINTS_CORRECT = 6
    POINTS_ALMOST = 2

    if competition_id == 3:
        sort_order_list = [int(team_id) for team_id in ALLSVENSKAN_2023.split(',')]
        current_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
        top_scorer = TOP_SCORER_2023
        most_assists = MOST_ASSISTS_2023
    else:
        current_standings = []
        top_scorer = ''
        most_assists = ''

    current_standings = [(pos, team) for pos, team in enumerate(current_standings, 1)]
    current_top_teams = current_standings[:TOP_BOTTOM]
    current_bottom_teams = current_standings[-TOP_BOTTOM:]

    standing_predictions = []
    for standing_prediction in all_standing_predictions:
        teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in standing_prediction.team_positions.all()]
        user_top_scorer = standing_prediction.top_scorer
        user_most_assists = standing_prediction.most_assists

        top_teams = teams[:TOP_BOTTOM]
        bottom_teams = teams[-TOP_BOTTOM:]

        teams = top_teams + bottom_teams

        bet_points = []
        for position, team in top_teams:
            points = 0
            if (position, team) in current_top_teams:
                points = POINTS_CORRECT
            elif team in [tup[1] for tup in current_top_teams]:
                points = POINTS_ALMOST
            bet_points.append(points)

        for position, team in bottom_teams:
            points = 0
            if (position, team) in current_bottom_teams:
                points = POINTS_CORRECT
            elif team in [tup[1] for tup in current_bottom_teams]:
                points = POINTS_ALMOST
            bet_points.append(points)
        points = sum(bet_points)

        standing_predictions.append({
            'user': standing_prediction.user,
            'teams': teams,
            'top_teams': top_teams,
            'bottom_teams': bottom_teams,
            'bet_points': bet_points,
            'points': points,
            'top_scorer': user_top_scorer,
            'most_assists': user_most_assists
        })

    teams = []

    current_standings = current_standings[:TOP_BOTTOM] + current_standings[-TOP_BOTTOM:]
    current_standings = [[((position, team), 0)] for position, team in current_standings]

    for i, _ in enumerate(current_standings):
        for row in standing_predictions:
            current_standings[i].append((row['teams'][i], row['bet_points'][i]))

    all_users = Bet.objects.values('user').filter(game__start_time__lt=current_datetime, game__start_time__year=current_datetime.year, game__competition__excluded=False).annotate(total_bets=Count('game'))

    competition = Competition.objects.get(pk=3)
    sort_order_list = [int(team_id) for team_id in ALLSVENSKAN_2023.split(',')]
    competition_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
    result_2023 = []
    for row in all_users:
        user = CustomUser.objects.get(pk=row['user'])

        user_bets = Bet.objects.select_related('game', 'game__home_team', 'game__away_team').exclude(game__home_goals__isnull=True).filter(user=user.id, game__start_time__lt=current_datetime, game__start_time__year=current_datetime.year, game__competition_exclude=False)

        points = 0
        goal_diff = 0
        goals_scored_diff = 0
        for bet in user_bets:
            points += bet.points
            if bet.game.home_team.id == 1:
                goal_diff += (bet.home_goals - bet.away_goals) - (bet.game.home_goals - bet.game.away_goals)
                goals_scored_diff += bet.home_goals - bet.game.home_goals
            else:
                goal_diff += (bet.away_goals - bet.home_goals) - (bet.game.away_goals - bet.game.home_goals)
                goals_scored_diff += bet.away_goals - bet.game.away_goals

        user_standing_prediction = StandingPrediction.objects.select_related('user').prefetch_related('team_positions').get(user=user.id, competition=competition)
        teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in user_standing_prediction.team_positions.all()]
        user_top_scorer = user_standing_prediction.top_scorer
        user_most_assists = user_standing_prediction.most_assists

        top_teams = teams[:TOP_BOTTOM]
        bottom_teams = teams[-TOP_BOTTOM:]

        bet_points = []
        for position, team in top_teams:
            points_temp = 0
            if (position, team) in current_top_teams:
                points_temp = POINTS_CORRECT
            elif team in [tup[1] for tup in current_top_teams]:
                points_temp = POINTS_ALMOST
            bet_points.append(points_temp)

        for position, team in bottom_teams:
            points_temp = 0
            if (position, team) in current_bottom_teams:
                points_temp = POINTS_CORRECT
            elif team in [tup[1] for tup in current_bottom_teams]:
                points_temp = POINTS_ALMOST
            bet_points.append(points_temp)
        table_points = sum(bet_points)

        result_2023.append({
            'user': user,
            'total_bets': row['total_bets'],
            'points': points,
            'table_points': table_points,
            'top_scorer': user_top_scorer,
            'most_assists': user_most_assists,
            'goal_diff': goal_diff,
            'goals_scored_diff': goals_scored_diff,
        })

    max_total = 0
    for row in result_2023:
        row['extra_bet'] = 0
        if row['top_scorer'] in TOP_SCORER_2023:
            row['extra_bet'] += 6
        if row['most_assists'] in MOST_ASSISTS_2023:
            row['extra_bet'] += 6
        total_points = row['points'] + row['table_points'] + row['extra_bet']
        row['total_points'] = total_points
        if total_points > max_total:
            max_total = total_points

    for row in result_2023:
        row['order'] = ((max_total - row['total_points']) * 100 + abs(row['goal_diff'])) * 100 + abs(row['goals_scored_diff'])

    result_2023.sort(key=lambda x: x['order'])

    prizes_10 = {
        '1': 'Årskort',
        '2': 'Halsduk (eller motsvarande belopp i MFF-shopen)',
        '3': '',
        '4-7': 'Betala för ovanstående',
        '8-10': 'Betala för ovanstående och arrangera fest',
    }

    count, rank = 0, 0
    previous = None
    for row in result_2023:
        current_value = row['order']
        count += 1
        if current_value != previous:
            rank += count
            previous = current_value
            count = 0
        row['rank'] = rank

    context = {
        'competition': competition,
        'standing_predictions': standing_predictions,
        'teams': current_standings,
        'top_scorer': top_scorer,
        'most_assists': most_assists,
        'result_2023': result_2023,
        'prizes_10': prizes_10,
        'TOP_BOTTOM': TOP_BOTTOM,
        'POINTS_CORRECT': POINTS_CORRECT,
        'POINTS_ALMOST': POINTS_ALMOST
    }
    return render(request, 'betting/standing_prediction_suggestion.html', context)


def statistics(request, year):
    ''' Calculates statistics regarding the bet '''
    current_datetime = timezone.now()

    def recent_games(number_of_games):
        return Game.objects.filter(start_time__lt=current_datetime, start_time__year=year, competition__excluded=False).order_by('-start_time')[:number_of_games].values('id')

    stats_table = Bet.objects.values('user__first_name').filter(game__start_time__lt=current_datetime, game__start_time__year=year, game__competition__excluded=False).annotate(
        total_bets=Count('user'),
        total_points=Sum('points'),
        average_points=Round(Avg('points'), 2),
        zero_points=Count(Case(When(points=0, then=1), output_field=IntegerField())),
        one_point=Count(Case(When(points=1, then=1), output_field=IntegerField())),
        three_points=Count(Case(When(points=3, then=1), output_field=IntegerField())),
        four_points=Count(Case(When(points=4, then=1), output_field=IntegerField())),
        six_points=Count(Case(When(points=6, then=1), output_field=IntegerField())),
        total_points_last_5=Sum('points', filter=Q(game__in=recent_games(5))),
        average_points_last_5=Round(Avg('points', filter=Q(game__in=recent_games(5))), 2),
        total_points_last_10=Sum('points', filter=Q(game__in=recent_games(10))),
        average_points_last_10=Round(Avg('points', filter=Q(game__in=recent_games(10))), 2),
        total_points_last_15=Sum('points', filter=Q(game__in=recent_games(15))),
        average_points_last_15=Round(Avg('points', filter=Q(game__in=recent_games(15))), 2)
    ).order_by('-total_points')

    # Assuming you have a predefined list of user names or IDs
    user_list = (Bet.objects
        .values('user__id', 'user__first_name')
        .filter(
            game__start_time__lt=current_datetime,
            game__start_time__year=year,
            game__competition__excluded=False
        )
        .distinct()
        .order_by('user__first_name')
    )

    # Dynamically generate the fields for each user's cumulative points
    user_cumulative_points = {f'user_{user["user__id"]}_cumulative_points': Window(Sum('bets__points', filter=Q(bets__user__id=user['user__id'])), order_by='start_time') for user in user_list}

    # Create the queryset
    game_stats = (
        Game.objects
        .filter(start_time__lt=current_datetime, start_time__year=year, competition__excluded=False)
        .prefetch_related('bets', 'bets__user')
        .select_related('home_team', 'away_team')
        .annotate(
            **user_cumulative_points
        )
        .values('id', 'start_time', 'home_team__name', 'away_team__name', *user_cumulative_points.keys())
        .distinct()
        .order_by('start_time')
    )

    context = {'stats_table': stats_table, 'user_list': user_list, 'game_stats': game_stats}
    return render(request, 'betting/statistics.html', context)


class calendar_subscription(ICalFeed):
    ''' A calendar feed with all the games '''
    product_id = '-//Bettingkingarna//All games//SV'
    timezone = 'Europe/Stockholm'
    file_name = "feed.ics"
    title = "Bettingkingarna"
    description = "Alla inlagda matcher för Bettingkingarna"

    def items(self):
        ''' Return all games '''
        return Game.objects.filter(competition__excluded=False)

    def item_guid(self, item):
        ''' Setting a UID for each item '''
        return f'Game-{item.id}@Bettingkingarna'

    def item_title(self, item):
        return f'{item}'

    def item_description(self, item):
        return f'{item.competition}'

    def item_start_datetime(self, item):
        ''' Define the start time for each event '''
        return item.start_time

    def item_end_datetime(self, item):
        ''' Define the end time for each event '''
        return item.start_time + timezone.timedelta(hours=2)


@login_required(login_url='betting:login')
def table_bet(request, competition_id):
    ''' Show bet for current user for a specific competition standings '''
    competition = get_object_or_404(Competition, pk=competition_id)
    teams = []
    team_list = []
    top_scorer = None
    most_assists = None
    most_points = None
    clean_sheets = None
    bet_positions = None
    if competition_id == 1:
        bet_positions = [1, 2, 3, 14, 15, 16]
    elif competition_id == 8:
        bet_positions = [1, 2, 3, 4, 13, 14, 15, 16]
    elif competition_id == 13:
        team_list = [Team.objects.get(name='Mjällby AIF')]
    elif competition_id == 17:
        team_list = [Team.objects.get(name='IFK Göteborg')]
    elif competition_id == 18:
        bet_positions = [1]

    try:
        user_bet = StandingPrediction.objects.get(user=request.user, competition=competition)
        teams = StandingPredictionTeam.objects.filter(standing_prediction=user_bet).order_by('position')
        top_scorer = user_bet.top_scorer
        most_assists = user_bet.most_assists
        most_points = user_bet.most_points
        clean_sheets = user_bet.clean_sheets

    except StandingPrediction.DoesNotExist:
        user_bet = StandingPrediction(user=request.user, competition=competition)

    if request.method == 'POST':
        if (competition_id == 8 and timezone.now() >= DEADLINE_2024) or \
           (competition_id == 13 and timezone.now() >= DEADLINE_2025) or \
           (competition_id == 17 and timezone.now() >= DEADLINE_2026) or \
           (competition_id == 18 and timezone.now() >= DEADLINE_VM_2026):
            messages.error(request, 'Deadline har passerat och inga nya eller ändrade bet kan läggas.')
            return redirect('betting:table-bet', competition_id)

        if competition_id in (13, 17):
            form = TeamPositionBetForm(competition=competition, teams=team_list, data=request.POST, instance=user_bet)
        else:
            form = TableBetForm(competition=competition, bet_positions=bet_positions, data=request.POST, instance=user_bet)
        if form.is_valid():
            user_bet = form.save(commit=False)
            user_bet.user = request.user
            user_bet.competition = competition
            user_bet.save()

            with transaction.atomic():
                StandingPredictionTeam.objects.filter(standing_prediction=user_bet).delete()

                if competition_id in (13, 17):
                    for team in team_list:
                        position = form.cleaned_data[f'position_team_{team.id}']
                        StandingPredictionTeam.objects.update_or_create(standing_prediction=user_bet, position=position, defaults={'team': team})
                else:
                    for position in bet_positions:
                        team = form.cleaned_data[f'position_{position}']
                        StandingPredictionTeam.objects.update_or_create(standing_prediction=user_bet, position=position, defaults={'team': team})

            return redirect('betting:table-bet', competition_id)
    else:
        if competition_id in (13, 17):
            form = TeamPositionBetForm(competition=competition, teams=team_list, instance=user_bet)
        else:
            form = TableBetForm(competition=competition, bet_positions=bet_positions, instance=user_bet)


    if (competition_id == 8 and timezone.now() >= DEADLINE_2024) or \
       (competition_id == 13 and timezone.now() >= DEADLINE_2025) or \
       (competition_id == 17 and timezone.now() >= DEADLINE_2026) or \
       (competition_id == 18 and timezone.now() >= DEADLINE_VM_2026):
        form = None

    context = {
        'form': form,
        'competition': competition,
        'teams': teams,
        'top_scorer': top_scorer,
        'most_assists': most_assists,
        'most_points': most_points,
        'clean_sheets': clean_sheets
    }

    return render(request, 'betting/table_bet.html', context)


def table_bet_summary(request, competition_id):
    ''' Show all bets regarding the current standings for a specific competition '''
    competition = get_object_or_404(Competition.objects.prefetch_related('teams'), pk=competition_id)

    all_standing_predictions = StandingPrediction.objects.select_related('user').prefetch_related('team_positions__team').filter(competition=competition).order_by('user__first_name')

    TOP_BOTTOM = 0
    POINTS_CORRECT = 0
    POINTS_ALMOST = 0
    standings = Standing.objects.filter(competition=competition).prefetch_related('team_positions').latest('round')

    if competition_id == 1 or competition_id == 8:
        if competition_id == 1: # Allsvenskan 2022
            sort_order_list = [23,3,6,4,7,18,1,22,15,5,13,11,8,24,20,9]
            top_scorer = ''
            most_assists = ''
            TOP_BOTTOM = 3
            POINTS_CORRECT = 6
            POINTS_ALMOST = 4
        elif competition_id == 8: # Allsvenskan 2024
            sort_order_list = list(standings.team_positions.values_list('team_id', flat=True).order_by('position'))
            top_scorer = standings.top_scorer
            most_assists = standings.most_assists
            TOP_BOTTOM = 4
            POINTS_CORRECT = 6
            POINTS_ALMOST = 2

        current_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
        current_standings = [(pos, team) for pos, team in enumerate(current_standings, 1)]
        current_top_teams = current_standings[:TOP_BOTTOM]
        current_bottom_teams = current_standings[-TOP_BOTTOM:]

        standing_predictions = []
        for standing_prediction in all_standing_predictions:
            teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in standing_prediction.team_positions.all()]
            user_top_scorer = standing_prediction.top_scorer
            user_most_assists = standing_prediction.most_assists

            top_teams = teams[:TOP_BOTTOM]
            bottom_teams = teams[-TOP_BOTTOM:]

            teams = top_teams + bottom_teams

            bet_points = []
            for position, team in top_teams:
                points = 0
                if (position, team) in current_top_teams:
                    points = POINTS_CORRECT
                elif team in [tup[1] for tup in current_top_teams]:
                    points = POINTS_ALMOST
                bet_points.append(points)

            for position, team in bottom_teams:
                points = 0
                if (position, team) in current_bottom_teams:
                    points = POINTS_CORRECT
                elif team in [tup[1] for tup in current_bottom_teams]:
                    points = POINTS_ALMOST
                bet_points.append(points)

            points = standing_prediction.calculate_points(standings, TOP_BOTTOM, POINTS_CORRECT, POINTS_ALMOST)

            standing_predictions.append({
                'user': standing_prediction.user,
                'teams': teams,
                'top_teams': top_teams,
                'bottom_teams': bottom_teams,
                'bet_points': bet_points,
                'points': points,
                'top_scorer': user_top_scorer,
                'most_assists': user_most_assists
            })

        # Hide all standing predictions if the competition has not started yet
        if competition_id == 8 and timezone.now() < DEADLINE_2024:
            standing_predictions = []

        teams = []

        current_standings = current_standings[:TOP_BOTTOM] + current_standings[-TOP_BOTTOM:]
        current_standings = [[((position, team), 0)] for position, team in current_standings]

        for i, _ in enumerate(current_standings):
            for row in standing_predictions:
                current_standings[i].append((row['teams'][i], row['bet_points'][i]))

    elif competition_id == 3: # Allsvenskan 2023
        sort_order_list = [int(team_id) for team_id in ALLSVENSKAN_2023.split(',')]
        current_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))
        top_scorer = TOP_SCORER_2023
        most_assists = MOST_ASSISTS_2023

        standing_predictions = []
        for standing_prediction in all_standing_predictions:
            teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in standing_prediction.team_positions.all()]
            user_top_scorer = standing_prediction.top_scorer
            user_most_assists = standing_prediction.most_assists

            bet_points = []
            for position, team in teams:
                diff = position - current_standings.index(team) - 1
                bet_points.append(-abs(diff))
            points = sum(bet_points)

            standing_predictions.append({
                'user': standing_prediction.user,
                'teams': teams,
                'bet_points': bet_points,
                'points': points,
                'top_scorer': user_top_scorer,
                'most_assists': user_most_assists
            })

        teams = []
        for i, team in enumerate(current_standings):
            teams.append([((i+1, team), 0)])
            for row in standing_predictions:
                teams[i].append((row['teams'][i], row['bet_points'][i]))

        current_standings = teams
    
    elif competition_id in (13, 17): # Allsvenskan 2025 and 2026
        sort_order_list = list(standings.team_positions.values_list('team_id', flat=True).order_by('position'))
        top_scorer = standings.top_scorer
        most_assists = standings.most_assists
        most_points = standings.most_points
        clean_sheets = standings.clean_sheets
    
        current_standings = sorted(competition.teams.all(), key=lambda team: sort_order_list.index(team.id))

        standing_predictions = []
        for standing_prediction in all_standing_predictions:
            teams = [(standing_prediction_team.position, standing_prediction_team.team) for standing_prediction_team in standing_prediction.team_positions.all()]
            user_top_scorer = standing_prediction.top_scorer
            user_most_assists = standing_prediction.most_assists
            user_most_points = standing_prediction.most_points
            user_clean_sheets = standing_prediction.clean_sheets

            bet_points = []
            for position, team in teams:
                diff = position - current_standings.index(team) - 1
                bet_points.append(-abs(diff))
            points = sum(bet_points)

            standing_predictions.append({
                'user': standing_prediction.user,
                'teams': teams,
                'bet_points': bet_points,
                'points': points,
                'top_scorer': user_top_scorer,
                'most_assists': user_most_assists,
                'most_points': user_most_points,
                'clean_sheets': user_clean_sheets
            })

        # Hide all standing predictions if the competition has not started yet
        if (competition_id == 13 and timezone.now() < DEADLINE_2025) or \
           (competition_id == 17 and timezone.now() < DEADLINE_2026):
            standing_predictions = []

        teams = []

        current_standings = [[((position, team), 0)] for position, team in enumerate(current_standings, 1)]

        for i, _ in enumerate(current_standings):
            for row in standing_predictions:
                for position, team in row['teams']:
                    list_position = row['teams'].index((position, team))
                    if i + 1 == position:
                        current_standings[i].append(((position, team), row['bet_points'][list_position]))
                    else:
                        current_standings[i].append(((i + 1, ), ))
    
    else:
        current_standings = []
        top_scorer = ''
        most_assists = ''
        most_points = ''
        clean_sheets = ''
        standing_predictions = []

    team_positions = TeamPosition.objects.filter(standing__competition=competition).values(
            'team__name',
            'position',
            'standing__round',
        ).order_by('team__name', 'standing__round')

    chart_data = {}
    for item in team_positions:
        team = item['team__name']
        chart_data[team] = chart_data.get(team, {})
        standing_round = item['standing__round']
        chart_data[team][standing_round] = item['position']

    context = {
        'competition': competition,
        'standing_predictions': standing_predictions,
        'teams': current_standings,
        'top_scorer': top_scorer,
        'most_assists': most_assists,
        'most_points': most_points,
        'clean_sheets': clean_sheets,
        'TOP_BOTTOM': TOP_BOTTOM,
        'POINTS_CORRECT': POINTS_CORRECT,
        'POINTS_ALMOST': POINTS_ALMOST,
        'chart_data': chart_data,
    }

    return render(request, 'betting/table_bet_summary.html', context)

@login_required(login_url='betting:login')
def competition_overview(request, competition_id):
    ''' Show the games and bet results for a specific competition '''
    current_datetime = timezone.now()
    competition = get_object_or_404(Competition, pk=competition_id)

    users_with_bets = CustomUser.objects.filter(
        bet__game__start_time__lt=current_datetime,
        bet__game__competition=competition
    ).distinct()

    # current_standing = Bet.objects.filter(
    #     user__in=users_with_bets,
    #     game__start_time__lt=current_datetime,
    #     game__competition=competition,
    #     game__home_goals__isnull=False
    # ).select_related('user', 'game', 'game__home_team', 'game__away_team').values(
    #     'user__id',
    # ).annotate(
    #     points=Sum('points'),
    #     goal_diff=Sum(
    #         Case(
    #             When(game__home_team__id=1,
    #                  then=F('home_goals') - F('away_goals') - (F('game__home_goals') - F('game__away_goals'))),
    #             default=F('away_goals') - F('home_goals') - (F('game__away_goals') - F('game__home_goals')),
    #             output_field=IntegerField(),
    #         )
    #     ),
    #     goals_scored_diff=Sum(
    #         Case(
    #             When(game__home_team__id=1,
    #                  then=F('home_goals') - F('game__home_goals')),
    #             default=F('away_goals') - F('game__away_goals'),
    #             output_field=IntegerField(),
    #         )
    #     )
    # ).annotate(
    #     rank=Window(
    #         expression=Rank(),
    #         order_by=[
    #             F('points').desc(),
    #             Abs(F('goal_diff')).asc(),
    #             Abs(F('goals_scored_diff')).asc(),
    #         ]
    #     )
    # )

    # previous_standing = Bet.objects.filter(
    #     user__in=users_with_bets,
    #     game__start_time__lt=current_datetime,
    #     game__competition=competition,
    #     game__home_goals__isnull=False
    # ).exclude(game=upcoming_game).select_related('user', 'game', 'game__home_team', 'game__away_team').values(
    #     'user__id',
    # ).annotate(
    #     points=Sum('points'),
    #     goal_diff=Sum(
    #         Case(
    #             When(game__home_team__id=1,
    #                  then=F('home_goals') - F('away_goals') - (F('game__home_goals') - F('game__away_goals'))),
    #             default=F('away_goals') - F('home_goals') - (F('game__away_goals') - F('game__home_goals')),
    #             output_field=IntegerField(),
    #         )
    #     ),
    #     goals_scored_diff=Sum(
    #         Case(
    #             When(game__home_team__id=1,
    #                  then=F('home_goals') - F('game__home_goals')),
    #             default=F('away_goals') - F('game__away_goals'),
    #             output_field=IntegerField(),
    #         )
    #     )
    # ).annotate(
    #     rank=Window(
    #         expression=Rank(),
    #         order_by=[
    #             F('points').desc(),
    #             Abs(F('goal_diff')).asc(),
    #             Abs(F('goals_scored_diff')).asc(),
    #         ]
    #     )
    # )

    upcoming_game = Game.objects.filter(
        start_time__gt=current_datetime,
        competition=competition
    ).order_by('start_time').first()

    latest_game = Game.objects.filter(
        start_time__lt=current_datetime,
        competition=competition
    ).order_by('start_time').last()

    current_standing_game = upcoming_game if upcoming_game else latest_game

    current_standing = current_standing_game.get_leaderboard()

    second_latest_game = Game.objects.filter(
        start_time__lt=current_standing_game.start_time,
        competition=competition
    ).order_by('start_time').last()

    previous_standing = second_latest_game.get_leaderboard() if second_latest_game else None

    user_data_dict = {}
    for data in current_standing:
        user_id = data['user'].id
        user_data_dict[user_id] = {k: v for k, v in data.items() if k not in {'user'}}

    if previous_standing:
        for data in previous_standing:
            user_id = data['user'].id
            user_data_dict[user_id] = user_data_dict.get(user_id, {})
            user_data_dict[user_id]['prev_position'] = data['position']

    result = []
    for user in users_with_bets:
        user_data = user_data_dict.get(user.id, {})
        user_data['user'] = user
        result.append(user_data)

    result.sort(key=lambda x: x['position'])

    all_games = Game.objects.select_related('competition', 'home_team', 'away_team').filter(competition=competition).prefetch_related('bets').order_by('start_time')
    if request.user.is_authenticated:
        user_bets = set(Bet.objects.filter(user=request.user, game__in=all_games).values_list('game_id', flat=True))
    else:
        user_bets = set()

    past_games, current_games, upcoming_games = [], [], []

    for game in all_games:
        game_info = {
            'game': game,
            'user_has_bet': game.id in user_bets
        }

        if game.start_time.date() == current_datetime.date() or current_datetime - timezone.timedelta(hours=12) <= game.start_time <= current_datetime + timezone.timedelta(hours=24):
            current_games.append(game_info)
        elif game.start_time < current_datetime:
            past_games.insert(0, game_info)
        else:
            upcoming_games.append(game_info)


    context = {
        'competition': competition,
        'result': result,
        'past_games': past_games,
        'current_games': current_games,
        'upcoming_games': upcoming_games
    }
    return render(request, 'betting/competition_overview.html', context)

def chart_data_view(request, competition_id):
    ''' Returns a json object with the data for a specific competition '''
    current_datetime = timezone.now()
    data = Bet.objects.filter(game__competition=competition_id, game__start_time__lt=current_datetime).annotate(
        game_start_time=F('game__start_time')
    ).annotate(
        cumulative_points=Window(
            expression=Sum('points'),
            partition_by=F('user'),
            order_by=F('game__start_time').asc()
        )
    ).values('user__first_name', 'game_start_time', 'cumulative_points').order_by('user', 'game_start_time')

    for item in data:
        item['game_start_time'] = item['game_start_time'].strftime('%Y-%m-%d %H:%M')

    # Structure data for Chart.js
    chart_data = {
        'labels': [],
        'datasets': []
    }

    # Get unique start times for the labels
    unique_start_times = sorted(set(item['game_start_time'] for item in data))
    chart_data['labels'] = unique_start_times

    # Prepare datasets for each user
    user_points = {}
    for item in data:
        user = item['user__first_name']
        if user not in user_points:
            user_points[user] = {
                'label': user,
                'data': [None] * len(unique_start_times),
                # 'borderColor': f'rgba({hash(user) % 255}, {(hash(user) // 2) % 255}, {(hash(user) // 3) % 255}, 1)',
                'fill': False,
            }
        index = unique_start_times.index(item['game_start_time'])
        user_points[user]['data'][index] = item['cumulative_points']

    chart_data['datasets'] = list(user_points.values())

    return JsonResponse(chart_data)


def world_cup_bet(request, competition_id):
    ''' Show bet for current user for a specific competition standings '''
    competition = get_object_or_404(Competition, pk=competition_id)

    users_with_bets = CustomUser.objects.filter(
        standingprediction__competition=competition
    ).distinct().order_by('first_name')

    result = {}

    for user in users_with_bets:
        user_bet = StandingPrediction.objects.get(user=user, competition=competition)
        teams = StandingPredictionTeam.objects.filter(standing_prediction=user_bet).prefetch_related('team').order_by('position')
        for team in teams:
            winner = team.team.name
        top_scorer = user_bet.top_scorer
        result[user.id] = {
            'user': user,
            'winner': winner,
            'top_scorer': top_scorer
        }

    context = {
        'competition': competition,
        'result': result,
    }

    return render(request, 'betting/world_cup_bet.html', context)

from collections import defaultdict


def _best_window_streak(point_sequence, window_size):
    n = len(point_sequence)
    if n < window_size or window_size <= 0:
        return None

    current_sum = sum(point_sequence[:window_size])
    best_sum = current_sum

    for i in range(window_size, n):
        current_sum += point_sequence[i] - point_sequence[i - window_size]
        if current_sum > best_sum:
            best_sum = current_sum

    return {
        'points': best_sum,
        'avg': round(best_sum / window_size, 2),
    }


def _predicted_malmo_outcome(bet):
    game = bet.game
    if game.home_team_id == 1:
        diff = bet.home_goals - bet.away_goals
    elif game.away_team_id == 1:
        diff = bet.away_goals - bet.home_goals
    else:
        return None

    if diff > 0:
        return 'win'
    if diff < 0:
        return 'loss'
    return 'draw'


def _longest_positive_streak(point_sequence):
    longest = current = 0
    for pts in point_sequence:
        if pts is not None and pts > 0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _summarize_bet_results(bet_list, min_bets_threshold=3, limit=10):
    result_counts = defaultdict(int)
    result_points_sum = defaultdict(int)

    for b in bet_list:
        res_str = b.result()
        result_counts[res_str] += 1
        result_points_sum[res_str] += b.points

    common_bets = [
        {
            'result': res,
            'count': cnt,
            'avg_points': round(result_points_sum[res] / cnt, 2),
        }
        for res, cnt in sorted(result_counts.items(), key=lambda x: (-x[1], x[0]))[:limit]
    ]

    best_bets = [
        {
            'result': res,
            'count': cnt,
            'avg_points': round(result_points_sum[res] / cnt, 2),
        }
        for res, cnt in result_counts.items()
        if cnt >= min_bets_threshold
    ]
    best_bets.sort(key=lambda r: (-r['avg_points'], -r['count'], r['result']))

    return common_bets, best_bets[:limit]

def _game_and_user_highlights(games, bets, users):
    bets_by_user = defaultdict(list)
    bets_by_game = defaultdict(list)
    for b in bets:
        bets_by_user[b.user_id].append(b)
        bets_by_game[b.game_id].append(b)

    users_by_id = {u.id: u for u in users}
    games_by_id = {g.id: g for g in games}

    best_game = None
    worst_game = None
    biggest_losses = []
    consensus_rows = []

    for gid, g_bets in bets_by_game.items():
        game = games_by_id.get(gid)
        if not game or not g_bets:
            continue

        total_pts = sum(b.points for b in g_bets)
        game_summary = {
            'game': game,
            'points': total_pts,
            'bet_count': len(g_bets),
            'avg_points': round(total_pts / len(g_bets), 2),
        }
        sort_key = (game_summary['points'], game_summary['avg_points'])
        if best_game is None or sort_key > (best_game['points'], best_game['avg_points']):
            best_game = game_summary
        if worst_game is None or sort_key < (worst_game['points'], worst_game['avg_points']):
            worst_game = game_summary

        # Konsensus
        result_counts = defaultdict(int)
        for b in g_bets:
            result_counts[b.result()] += 1
        if len(g_bets) >= 2:
            top_result, top_count = max(result_counts.items(), key=lambda x: x[1])
            unique_results = len(result_counts)
            total = len(g_bets)
            consensus_rows.append({
                'game': game,
                'total_bets': total,
                'unique_results': unique_results,
                'top_result': top_result,
                'top_count': top_count,
                'top_share': round((top_count / total) * 100, 1),
                'diversity_ratio': round(unique_results / total, 2),
            })

        # Största tappet mot övriga
        if len(g_bets) >= 3:
            points_by_user = {b.user_id: b.points for b in g_bets}
            for uid, pts in points_by_user.items():
                others_pts = [p for other_uid, p in points_by_user.items() if other_uid != uid]
                min_others = min(others_pts)
                deficit_vs_min = min_others - pts
                if deficit_vs_min > 0:
                    biggest_losses.append({
                        'user': users_by_id[uid],
                        'game': game,
                        'user_points': pts,
                        'min_others': min_others,
                        'deficit_vs_min': deficit_vs_min,
                    })

    biggest_losses.sort(key=lambda r: (-r['deficit_vs_min'], r['user_points']))

    high_scoring_rows = []
    for u in users:
        u_bets = bets_by_user[u.id]
        total = len(u_bets)
        if not total:
            continue
        high_scoring = sum(1 for b in u_bets if (b.home_goals + b.away_goals) >= 3)
        high_scoring_rows.append({
            'user': u,
            'total_bets': total,
            'high_scoring': high_scoring,
            'high_pct': round((high_scoring / total) * 100, 1),
            'avg_goals': round(sum(b.home_goals + b.away_goals for b in u_bets) / total, 2),
        })
    high_scoring_rows.sort(key=lambda r: (-r['high_pct'], -r['avg_goals']))

    return {
        'best_game_overall': best_game,
        'worst_game_overall': worst_game,
        'biggest_losses': biggest_losses[:5],
        'high_scoring_rows': high_scoring_rows,
        'most_consensus': sorted(
            consensus_rows,
            key=lambda r: (-r['top_share'], r['unique_results'], -r['total_bets']),
        )[:5],
        'least_consensus': sorted(
            consensus_rows,
            key=lambda r: (-r['diversity_ratio'], -r['unique_results'], -r['total_bets']),
        )[:5],
    }


def year_highlights(request, year):
    ''' Årsstatistik för alla matcher under `year` där tävlingen inte är exkluderad '''
    current_datetime = timezone.now()

    games = list(
        Game.objects.filter(
            start_time__year=year,
            start_time__lt=current_datetime,
            competition__excluded=False,
        )
        .select_related('home_team', 'away_team', 'competition')
        .order_by('start_time', 'id')
    )
    game_ids = [g.id for g in games]
    total_games = len(game_ids)

    bets = list(
        Bet.objects.filter(game_id__in=game_ids)
        .select_related('user', 'game', 'game__home_team', 'game__away_team')
    )

    users = list(
        CustomUser.objects.filter(id__in={b.user_id for b in bets})
        .order_by('first_name', 'username')
    )

    bets_by_user_game = defaultdict(dict)
    for bet in bets:
        bets_by_user_game[bet.user_id][bet.game_id] = bet

    six_point_rows = []
    zero_point_rows = []
    missed_bet_rows = []
    streak_rows = []
    efficiency_rows = []

    for user in users:
        u_bets = bets_by_user_game[user.id]

        count_6 = sum(1 for b in u_bets.values() if b.points == 6)
        count_0 = sum(1 for b in u_bets.values() if b.points == 0)
        missing_bets = max(0, total_games - len(u_bets))
        total_missed = missing_bets

        six_point_rows.append({'user': user, 'count': count_6})
        zero_point_rows.append({'user': user, 'count': count_0})
        missed_bet_rows.append({
            'user': user,
            'missing_bets': missing_bets,
            'zero_points': count_0,
            'total_missed': total_missed,
        })

        seq = [u_bets[gid].points if gid in u_bets else 0 for gid in game_ids]
        s3 = _best_window_streak(seq, 3)
        s5 = _best_window_streak(seq, 5)
        s10 = _best_window_streak(seq, 10)
        longest_streak = _longest_positive_streak(seq)

        streak_rows.append({
            'user': user,
            'streak_3': s3,
            'streak_5': s5,
            'streak_10': s10,
            'longest_streak': longest_streak,
        })

        placed_count = len(u_bets)
        total_pts = sum(b.points for b in u_bets.values())
        hits = sum(1 for b in u_bets.values() if b.points > 0)
        efficiency_rows.append({
            'user': user,
            'placed_bets': placed_count,
            'total_points': total_pts,
            'avg_points': round(total_pts / placed_count, 2) if placed_count else 0.0,
            'hit_rate': round((hits / placed_count) * 100, 1) if placed_count else 0.0,
        })

    six_point_rows.sort(key=lambda r: r['count'], reverse=True)
    zero_point_rows.sort(key=lambda r: r['count'], reverse=True)
    missed_bet_rows.sort(key=lambda r: (r['total_missed'], r['zero_points']), reverse=True)
    streak_rows.sort(
        key=lambda r: (
            r['longest_streak'],
            r['streak_10']['avg'] if r['streak_10'] else -1,
            r['streak_5']['avg'] if r['streak_5'] else -1,
            r['streak_3']['avg'] if r['streak_3'] else -1,
        ),
        reverse=True,
    )
    efficiency_rows.sort(key=lambda r: (r['avg_points'], r['hit_rate']), reverse=True)

# Flest bet där spelaren gissat Malmö-vinst / oavgjort / Malmö-förlust (inkl. %)
    malmo_pred_win_counts = defaultdict(int)
    malmo_pred_draw_counts = defaultdict(int)
    malmo_pred_loss_counts = defaultdict(int)

    for b in bets:
        pred = _predicted_malmo_outcome(b)
        if pred == 'win':
            malmo_pred_win_counts[b.user_id] += 1
        elif pred == 'draw':
            malmo_pred_draw_counts[b.user_id] += 1
        elif pred == 'loss':
            malmo_pred_loss_counts[b.user_id] += 1

    def _build_malmo_rows(counts_dict):
        rows = []
        for u in users:
            win_c = malmo_pred_win_counts[u.id]
            draw_c = malmo_pred_draw_counts[u.id]
            loss_c = malmo_pred_loss_counts[u.id]
            total_malmo = win_c + draw_c + loss_c
            cnt = counts_dict[u.id]
            pct = round((cnt / total_malmo) * 100, 1) if total_malmo else 0.0
            rows.append({
                'user': u,
                'count': cnt,
                'pct': pct,
            })
        rows.sort(key=lambda r: (-r['count'], -r['pct']))
        return rows

    malmo_win_rows = _build_malmo_rows(malmo_pred_win_counts)
    malmo_draw_rows = _build_malmo_rows(malmo_pred_draw_counts)
    malmo_loss_rows = _build_malmo_rows(malmo_pred_loss_counts)

    # Årets vanligaste bet & bästa bet (snittpoäng)
    min_bets_threshold = 3
    malmo_home_bets = [b for b in bets if b.game.home_team_id == 1]
    malmo_away_bets = [b for b in bets if b.game.away_team_id == 1]
    other_bets = [b for b in bets if b.game.home_team_id != 1 and b.game.away_team_id != 1]

    common_bets_home, best_bets_home = _summarize_bet_results(malmo_home_bets, min_bets_threshold)
    common_bets_away, best_bets_away = _summarize_bet_results(malmo_away_bets, min_bets_threshold)
    common_bets_other, best_bets_other = _summarize_bet_results(other_bets, min_bets_threshold)

    context = {
        'year': year,
        'total_games': total_games,
        'six_point_rows': six_point_rows,
        'zero_point_rows': zero_point_rows,
        'missed_bet_rows': missed_bet_rows,
        'streak_rows': streak_rows,
        'malmo_win_rows': malmo_win_rows,
        'malmo_draw_rows': malmo_draw_rows,
        'malmo_loss_rows': malmo_loss_rows,
        'common_bets_home': common_bets_home,
        'best_bets_home': best_bets_home,
        'common_bets_away': common_bets_away,
        'best_bets_away': best_bets_away,
        'common_bets_other': common_bets_other,
        'best_bets_other': best_bets_other,
        'min_bets_threshold': str(min_bets_threshold),
        'efficiency_rows': efficiency_rows,
    }

    context.update(_game_and_user_highlights(games, bets, users))

    return render(request, 'betting/year_highlights.html', context)