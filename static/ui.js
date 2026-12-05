(function () {
    function closeAll(except) {
        document.querySelectorAll('.info-tip.open').forEach(function (el) {
            if (el !== except) {
                el.classList.remove('open');
            }
        });
    }

    function reposition(tip) {
        var text = tip.querySelector('.info-tip-text');
        if (!text) return;
        text.style.setProperty('--tip-shift', '0px');
        var rect = tip.getBoundingClientRect();
        var width = text.offsetWidth || 0;
        var center = rect.left + rect.width / 2;
        var shift = 0;
        if (center - width / 2 < 8) {
            shift = 8 - (center - width / 2);
        } else if (center + width / 2 > window.innerWidth - 8) {
            shift = (window.innerWidth - 8) - (center + width / 2);
        }
        text.style.setProperty('--tip-shift', Math.round(shift) + 'px');
    }

    document.addEventListener('click', function (event) {
        var tip = event.target.closest ? event.target.closest('.info-tip') : null;
        if (tip) {
            event.preventDefault();
            event.stopPropagation();
            var open = !tip.classList.contains('open');
            closeAll(tip);
            tip.classList.toggle('open', open);
            if (open) {
                reposition(tip);
            }
            return;
        }
        closeAll(null);
    });

    window.addEventListener('resize', function () {
        var open = document.querySelector('.info-tip.open');
        if (open) {
            reposition(open);
        }
    });
})();
