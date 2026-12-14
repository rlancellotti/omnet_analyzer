#!/usr/bin/env python3
# analyze_data V2.1
import argparse
import math
import pathlib
import json
import sqlite3
import sys
import numpy as np

parser = argparse.ArgumentParser()
parser.add_argument('-c', '--config', help='.json file, Default config.json')
parser.add_argument('-d', '--db', help='database file, Default test.db')
parser.add_argument('-v', '--verbose', action='store_true', help='verbose operation')
parser.add_argument('-C', '--confidence', type=float, default=95.0,
                    help='confidence level (in %%) of the Student-t confidence interval reported for each metric, '
                         'computed over the runs (repetitions) of a scenario. Default 95')
parser.add_argument('--stddev', action='store_true',
                    help='legacy output: report the standard deviation over the runs (sigma(...) columns) '
                         'instead of the confidence interval half-width')

#parser.add_argument('-n', '--no-header', dest='noheader', const=True, default=False, action='store_const', help='do not print header')
args = parser.parse_args()
if not 0.0 < args.confidence < 100.0:
    parser.error('--confidence must be strictly between 0 and 100')


def _betacf(a, b, x, maxit=300, eps=3e-16):
    # continued fraction for the regularized incomplete beta function (Numerical Recipes, betacf)
    fpmin = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > fpmin else fpmin)
    h = d
    for m in range(1, maxit + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > fpmin else fpmin)
        c = 1.0 + aa / c
        c = c if abs(c) > fpmin else fpmin
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > fpmin else fpmin)
        c = 1.0 + aa / c
        c = c if abs(c) > fpmin else fpmin
        de = d * c
        h *= de
        if abs(de - 1.0) < eps:
            break
    return h


def _betai(a, b, x):
    # regularized incomplete beta function I_x(a, b)
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(lbt) * _betacf(a, b, x) / a
    return 1.0 - math.exp(lbt) * _betacf(b, a, 1.0 - x) / b


def _t_cdf(t, df):
    p = 0.5 * _betai(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - p if t >= 0 else p


def t_quantile(p, df):
    # quantile of the Student t distribution with df degrees of freedom (p > 0.5)
    try:
        from scipy.stats import t as student_t
        return float(student_t.ppf(p, df))
    except ImportError:
        lo, hi = 0.0, 1.0
        while _t_cdf(hi, df) < p:
            hi *= 2.0
        for _ in range(200):
            mid = 0.5 * (lo + hi)
            if _t_cdf(mid, df) < p:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)


def ci_halfwidth(samples, confidence):
    # half-width of the confidence interval for the mean of IID samples:
    #   t_{n-1, 1-alpha/2} * S(n) / sqrt(n),  S(n) = sample std. dev. (n-1 denominator)
    n = len(samples)
    if n < 2:
        return float('nan')
    alpha = 1.0 - confidence / 100.0
    return t_quantile(1.0 - alpha / 2.0, n - 1) * float(np.std(samples, ddof=1)) / math.sqrt(n)


_warned_single_run = False


def spread(samples):
    # dispersion column: CI half-width (default) or legacy population std. dev.
    global _warned_single_run
    if args.stddev:
        return float(np.std(samples))
    if len(samples) < 2 and not _warned_single_run:
        print('warning: scenario with fewer than 2 runs, confidence interval reported as nan '
              '(use repeat = N in the .ini file)', file=sys.stderr)
        _warned_single_run = True
    return ci_halfwidth(samples, args.confidence)


def spread_label(name):
    if args.stddev:
        return 'sigma(%s)' % name
    return 'CI(%g%%,%s)' % (args.confidence, name)

def load_config(configname):
    with open(configname) as f:
        return json.load(f)

def aggregate_scenarios(sceanrios):
    rv = {}
    for s in sceanrios:
        name=s[1]
        run=s[2]
        scenario_id=s[0]
        if not name in rv:
            rv[name]={'sceanrio_ids': [scenario_id], 'runs': [run], 'params': list(s[3:])}
        else:
            rv[name]['sceanrio_ids'].append(scenario_id)
            rv[name]['runs'].append(run)
    return rv

def get_scenarios(conn, scenarios):
    c = conn.cursor()
    range_params = scenarios.get("range", [])
    fixed_params = scenarios["fixed"]
    where_clause = None
    for p in fixed_params:
        where_clause = "%s AND %s = '%s'" % (where_clause, p, fixed_params[p]) if where_clause is not None else "%s = '%s'" % (p, fixed_params[p])
    extract_clause = None
    for p in range_params:
        extract_clause = "%s, %s" % (extract_clause, p) if extract_clause is not None else "%s" % (p)
    # print(extract_clause)
    if where_clause is not None:
        query = ''' SELECT rowid, name, run%s FROM scenario WHERE %s %s ''' % (', ' + extract_clause if extract_clause is not None else '',
                                                                where_clause, 'ORDER BY ' + extract_clause if extract_clause is not None else '')
    else:
        query = ''' SELECT rowid, name, run%s FROM scenario %s ''' % (', ' + extract_clause if extract_clause is not None else '', 
                                                                'ORDER BY ' + extract_clause if extract_clause is not None else '')
    #print(query)
    c.execute(query)
    rv = aggregate_scenarios(c.fetchall())
    # print(rv)
    return rv

def get_values(conn, scenario_ids, metrics):
    # print(scenario_id)
    c = conn.cursor()
    rv = []
    for m in metrics:
        samples=[]
        for sid in scenario_ids:
            query = ''' SELECT value FROM value WHERE scenarioid = '%s' AND metric = '%s' AND aggregation = '%s' ''' % (sid, m["metric"], m["aggr"])
            #print(query)
            c.execute(query)
            try:
                samples.append(float(c.fetchone()[0]))
            except :
                print('exception when parsing result of this query: '+ query)
        mean=np.mean(samples)
        rv.append(mean)
        rv.append(spread(samples))
    return rv

def do_analysis(conn, analysis):
    # print(analysis, type(analysis))
    outfile = analysis.get("outfile")
    pathlib.Path(outfile).parent.mkdir(parents=True, exist_ok=True)
    f = open(outfile, "w")
    scenarios = get_scenarios(conn, analysis["scenarios"])
    header = None
    for p in analysis["scenarios"]["range"]:
        header = "%s\t%s" % (header, p) if header is not None else "#%s" % (p)
    header = header if header is not None else '#' 
    for m in analysis["metrics"]:
        if m["aggr"]!='none':
            name = "%s(%s)" % (m["aggr"], m["metric"])
        else:
            name = m["metric"]
        header = "%s\t%s\t%s" % (header, name, spread_label(name))
    f.write("%s\n" % header)
    # print(header)
    for s in scenarios:
        # print(scenarios[s]['sceanrio_ids'])
        val = get_values(conn, scenarios[s]['sceanrio_ids'], analysis["metrics"])
        out = None
        for v in scenarios[s]['params'] + val:
            out = "%s\t%s" % (out, v) if out is not None else "%s" % (v)
        f.write("%s\n" % out)
        # print(out)
    f.close()

def get_bins(conn, sid, histogram_name):
    c = conn.cursor()
    query = ''' SELECT bins FROM histogram WHERE scenarioid = '%s' AND histogram = '%s' ''' % (sid, histogram_name)
    #print(query)
    c.execute(query)
    bins=json.loads(c.fetchone()[0])
    return bins

def do_histogram(conn, analysis):
    #print('histogram: '+ str(analysis))
    outfile = analysis.get("outfile")
    pathlib.Path(outfile).parent.mkdir(parents=True, exist_ok=True)
    scenarios = get_scenarios(conn, {'fixed': analysis['scenario']})
    for s in scenarios:
        bins=[]
        for sid in scenarios[s]['sceanrio_ids']:
            bins.append(get_bins(conn, sid, analysis['histogram']))
            #print(bins)
        mergedbins=merge_histograms(bins)
        with open(outfile, "w") as f:
            f.write('#value\tsamples\t%s\n' % spread_label('samples'))
            for r in mergedbins:
                f.write(f"{r['value']}\t{r['samples']}\t{r['sigma']}\n")
    return None

def interpolate_point(p0, p1, x):
    # p0, p1 are dict in format {'value': X, 'samples':Y}
    return (p0['samples']*(p1['value']-x)+p1['samples']*(x-p0['value']))/(p1['value']-p0['value'])

def interpolate(bins, x):
    #find two points as close as possible to x
    for i in (range(1,len(bins))):
        p0=bins[i-1]
        p1=bins[i]
        if p1['value']>x : 
            return interpolate_point(p0, p1, x)
    return interpolate_point(p0, p1, x)

def normalize_bins(bins):
    tot_samples=int(np.sum([bins[i]['samples'] for i in range(len(bins))]))
    nsteps=len(bins)
    # bins hold the lower edge of each bin; the last entry is the overflow bin, whose
    # value is the upper edge of the histogram range: nsteps entries -> nsteps-1 intervals.
    # (the previous expression lacked parentheses: last-first/nsteps ~= last, so the pdf
    # was scaled by ~1/nsteps instead of integrating to 1)
    step_width=(bins[-1]['value']-bins[0]['value'])/max(nsteps-1, 1)
    rv=[{'value': bins[i]['value'], 'samples': bins[i]['samples']/tot_samples/step_width} for  i in range(len(bins))]
    # check
    # print('normalization check (should be 1):', np.sum([r['samples'] for r in rv])*step_width)
    return rv

def merge_histograms(histbins: list):
    # interpolates multiple histograms. 
    # Each bin has the structure {value: X, samples, Y}
    # normalize each histogram so that it contains a pdf, now we can compare hostograms with different bin width and number fo samples
    histbins=[normalize_bins(bins) for bins in histbins]
    nsteps=round(np.average([len(bins) for bins in histbins]))
    #print("#bins: ", [len(bins) for bins in histbins], f'interpolation uses {nsteps} bins')
    minvalue=np.average([bins[0]['value'] for bins in histbins])
    #print("#min: ", [bins[0]['value'] for bins in histbins], f'interpolation uses {minvalue}')
    maxvalue=np.average([bins[-1]['value'] for bins in histbins])
    #print("#max: ", [bins[-1]['value'] for bins in histbins], f'interpolation uses {maxvalue}')
    step_width=(maxvalue-minvalue)/nsteps
    rv=[]
    for i in range(nsteps):
        x=i*step_width+minvalue
        newsamples=[interpolate(bins, x) for bins in histbins]
        rv.append({'value': x,
           'samples': float(np.average(newsamples)),
           'sigma': spread(newsamples)})
        #rv.append({'value': histbins[0][i]['value'], 
        #           'samples': histbins[0][i]['samples'], 
        #           'sigma': 0})
    return rv

if __name__ == '__main__':
    configname = args.config if args.config else "config.json"
    dbname = args.db if args.db else "test.db"
    config = load_config(configname)
    conn = sqlite3.connect(dbname)
    analyses = config["analyses"]
    if args.verbose:
        print("Analyzing data from %s using config %s" %(dbname, configname))
    for a in analyses:
        if args.verbose:
            print(a)
        if analyses[a].get('metrics'):
            do_analysis(conn, analyses[a])
        if analyses[a].get('histogram'):
            do_histogram(conn, analyses[a])    

    #"analyses": {
    #        "test1": {
    #            "outfile": "test1.data",
    #            "scenarios": {
    #                "fixed": {"NA": "5", "NB": "45", "muA": "1.0", "muB": "1.0", "thetaA": "1"},
    #                "range": ["thetaB"]
    #            },
    #            "metrics": [
    #                {"metric": "DropJ", "aggr": "avg"},
    #                {"metric": "TotJ", "aggr": "avg"}
    #            ]
    #        }
    #    }
