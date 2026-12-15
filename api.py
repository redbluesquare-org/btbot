from datetime import datetime
from flask import Flask, request, g, jsonify, make_response, render_template
from flask_restful import Resource, Api
from flask_cors import CORS
import models.prices as prices
import models.trades as trades
import sqlite3
import pandas as pd
import os
from dotenv import load_dotenv
load_dotenv()

app = Flask(__name__)
CORS(app)
api = Api(app)

DB_PATH = os.getenv('DB_PATH')

def parse_date_param():
    raw_date = request.args.get("date")
    if not raw_date:
        return None, None
    try:
        parsed = datetime.strptime(raw_date.strip(), "%Y-%m-%d").date()
        return parsed.isoformat(), None
    except ValueError:
        return None, ("Invalid date format; expected YYYY-MM-DD", 400)

class Db_connect():
    def __init__(self):
        super().__init__()
        
    def get_db(self):
        
        db = getattr(g, '_database', None)
        if db is None:
            db = g._database = sqlite3.Connection(database=DB_PATH)
            db.row_factory = sqlite3.Row
        return db
    
    @app.teardown_appcontext
    def close_connection(exception):
        db = getattr(g, '_database', None)
        if db is not None:
            db.close()

class igTrades(Resource):
    def delete(self):
        pass

    def get(self, days = 10):
        db = Db_connect().get_db()
        c = db.cursor()
        t = trades.Trades()
        results = t.getPreviousTrades(days=days)
        result = t.getTradeByOpenDatePrice(db, c, results)
        return result

class TradePrices(Resource):
    def delete(self, epic):
        pass

    def get(self, epic = None, scale = None):
        db = Db_connect().get_db()
        c = db.cursor()
        p = prices.Prices()
        if epic == None:
            return []
        results = p.get_ohlc(db=db, c=c, epic=epic, scale=scale, records=1000).fillna(0)
        return jsonify(results.to_dict(orient='records'))

class Epics(Resource):
    def get(self):
        db = Db_connect().get_db()
        c = db.cursor()
        t = trades.Trades()
        epics = t.get_epics(c)
        if not epics:
            epics = ["IX.D.DOW.DAILY.IP"]
        return jsonify(epics)

class RecentTrades(Resource):
    def get(self, days=14):
        db = Db_connect().get_db()
        c = db.cursor()
        t = trades.Trades()
        df = t.get_recent_trades(c=c, days=days, limit=1000)
        if df is None or df.empty:
            return jsonify([])
        records = df.where(pd.notna(df), None).to_dict(orient='records')
        return jsonify(t.clean_records(records))

class Trades(Resource):
    def delete(self, epic):
        pass

    def get(self, epic=None):
        if epic is None:
            return jsonify([])

        selected_date, err = parse_date_param()
        if err:
            return {"error": err[0]}, err[1]

        db = Db_connect().get_db()
        c = db.cursor()
        t = trades.Trades()
        df = t.get_trade_history_for_chart(
            c=c,
            epic=epic,
            trade_date=selected_date,
            limit=1000
        )
        if df is None or df.empty:
            return jsonify([])
        records = df.where(pd.notna(df), None).to_dict(orient='records')
        return jsonify(t.clean_records(records))

@app.route("/")
def index():
    return render_template("index.html")

api.add_resource(Epics, '/api/epics')
api.add_resource(RecentTrades, '/api/trades/recent', '/api/trades/recent/<int:days>')
api.add_resource(igTrades, '/api/ig-trades/','/api/ig-trades/<int:days>')
api.add_resource(TradePrices, '/api/prices/', '/api/prices/<string:epic>/<string:scale>')
api.add_resource(Trades, '/api/trades/', '/api/trades/<string:epic>')

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
